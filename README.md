# pi-keymux

pi-keymux uses a Raspberry Pi 4 as a Bluetooth keyboard remapper and USB HID keyboard. The Python daemon exclusively grabs the selected evdev keyboard, feeds a pure mapping engine, and writes bitmap-style HID reports to a configfs gadget. A separate FastAPI web process talks to the daemon over a Unix socket and edits a versioned JSON configuration.

## Project tree

```text
pi-keymux/
├── README.md
├── config.json
├── install.sh
├── uninstall.sh
├── allowlist.example.json
├── daemon.py                         # Standard-library PC agent
├── pyproject.toml
├── requirements.txt
├── pi_keymux/
│   ├── actions.py                    # Background HTTP / serial actions
│   ├── config.py                     # Pydantic validation and atomic config
│   ├── daemon.py                     # evdev, HID, reconnect, Unix control socket
│   ├── hid.py                        # HID reports and non-blocking writer
│   ├── ipc.py                        # Unix-socket client
│   ├── keymap.py                     # evdev names to HID usages
│   ├── mapping.py                    # Pure mapping state machine
│   ├── static/index.html              # No-build-step web UI
│   └── web.py                        # FastAPI UI/API
├── scripts/
│   ├── setup-gadget.sh
│   └── teardown-gadget.sh
├── systemd/
│   ├── pi-keymux-gadget.service
│   ├── pi-keymux-daemon.service
│   └── pi-keymux-web.service
└── tests/
    ├── test_config.py
    ├── test_hid.py
    ├── test_ipc.py
    ├── test_scheduler.py
    ├── test_text.py
    ├── test_actions.py
    ├── test_agent.py
    └── test_mapping.py
```

## Install

On Raspberry Pi OS Lite 64-bit Bookworm, from this project directory:

```sh
sudo ./install.sh
sudo reboot
```

The installer installs the OS and Python dependencies, creates `/etc/pi-keymux/config.json` on first install, configures the USB-C controller for peripheral mode, enables `dwc2`/`libcomposite`, and enables the systemd units. It is safe to run again; an existing config is preserved. The boot configuration edits are intended for Bookworm's `/boot/firmware/config.txt` and single-line `/boot/firmware/cmdline.txt`.

The Pi's USB-C connector must support data in the selected power/USB arrangement. The Pi 4 has one USB-C power connector; connecting it to a PC also supplies power, so do not simultaneously feed power into that connector from another supply. Check the actual board, cable, and PC port before connecting.

## Pair Bluetooth keyboard

Pair with the keyboard using the Pi's local console or SSH:

```text
sudo bluetoothctl
power on
agent on
default-agent
scan on
# Note the keyboard MAC address from the scan output
pair AA:BB:CC:DD:EE:FF
trust AA:BB:CC:DD:EE:FF
connect AA:BB:CC:DD:EE:FF
quit
```

Open `http://<pi-address>:8080`, go to **Devices & Settings**, refresh the evdev device list, and choose the Bluetooth keyboard. Device matching stores stable descriptive fields (name/uniq/phys), not only the changing `eventN` number. The daemon grabs the chosen device exclusively and retries discovery after disconnects.

## Verify the USB gadget

After reboot, connect the Pi USB-C port to the PC with a data-capable cable:

```sh
ls -l /dev/hidg0
sudo dmesg | tail -n 40
systemctl status pi-keymux-gadget pi-keymux-daemon pi-keymux-web
```

`/dev/hidg0` should exist and the PC should enumerate a USB keyboard. The HID interface uses a 232-bit keyboard usage bitmap for rollover and a separate consumer-control report ID for media keys. The setup script waits for a UDC; if none appears, inspect the boot overlay and `dmesg`. USB enumeration and Bluetooth behavior require validation on the actual Pi and PC.

## GUI

The UI listens on `0.0.0.0:8080` by default. Dashboard buttons switch modes, show keyboard/gadget/daemon status, and display recent key events. **Modes** supports mode CRUD, inheritance, key binding edits, capture from the Bluetooth keyboard, and JSON import/export. **Deck** provides per-mode large action buttons. **Devices & Settings** selects the input, offers basic `bluetoothctl` commands, and restores config backups.

For LAN use, set a password hash in `/etc/pi-keymux/config.json` under `web.password_hash`. Generate a hash on the Pi with:

```sh
/opt/pi-keymux/venv/bin/python -c 'import hashlib,secrets; s=secrets.token_bytes(16); print("pbkdf2_sha256$"+s.hex()+"$"+hashlib.pbkdf2_hmac("sha256",input("Password: ").encode(),s,310000).hex())'
```

Save that string as the value, then restart `pi-keymux-web`. The cookie is HTTP-only, signed with a local key, and expires after 12 hours. The default UI uses plain HTTP, so use a trusted LAN or put it behind a TLS reverse proxy for remote access.

## Modes and rules

`config.json` ships with **Normal**, **Custom**, and **Keybinds**. Rules live under each mode's `rules` object and inherit by key from `extends`. Supported rule forms are:

```json
{"type":"remap","key":"KEY_B"}
{"type":"chord","keys":["KEY_LEFTCTRL","KEY_C"]}
{"type":"tap_hold","timeout_ms":180,"tap":{"type":"remap","key":"KEY_ESC"},"hold":{"type":"remap","key":"KEY_LEFTCTRL"}}
{"type":"layer","name":"nav","map":{"KEY_H":{"type":"remap","key":"KEY_LEFT"}}}
{"type":"macro","steps":[{"type":"key_down","key":"KEY_LEFTCTRL"},{"type":"key","key":"KEY_S"},{"type":"key_up","key":"KEY_LEFTCTRL"},{"type":"delay","ms":40},{"type":"type_text","text":"saved"}]}
{"type":"consumer","key":"KEY_VOLUMEUP"}
{"type":"disabled"}
{"type":"pc_command","transport":"hid","keys":["KEY_LEFTCTRL","KEY_F13"]}
```

Mode hotkeys are configured at top level as chord strings to target mode names. The `emergency_chord` always returns to `Normal`. Mode changes and device disconnects release all held outputs.

Invalid JSON/config updates produce an explicit error and are not applied. The daemon watches the config file and retains its last valid state on invalid edits. Successful writes are atomic and retain the most recent 10 prior versions in `/etc/pi-keymux/backups/`.

## PC command actions / Deck

`pc_command` supports:

* `hid`: send a key list/chord, including F13-F24 (useful as a PC-side Stream Deck trigger).
* `http`: GET/POST JSON with optional bearer token, bounded timeout, and bounded retries. It runs in a worker pool and never blocks the mapping loop.
* `usb_serial`: newline-delimited `{name,args}` JSON to `/dev/ttyGS0`, then reads a newline-delimited response until its bounded timeout; enable this optional composite CDC-ACM function by setting `PI_KEYMUX_USB_SERIAL=1` in `/etc/default/pi-keymux`, then restart the gadget and daemon services.

The included `daemon.py` is a standard-library desktop PC agent. Copy `allowlist.example.json` to `allowlist.json`, replace executable paths with locally installed tools, and start it on the PC:

```sh
PI_KEYMUX_AGENT_TOKEN='a-long-random-shared-token' python daemon.py --host 0.0.0.0 --port 8765 --allowlist allowlist.json
```

Use the same token in a `pc_command` HTTP action pointing to `http://<pc-address>:8765/action`. The agent accepts only `{name,args}` requests and resolves names through the local JSON allowlist; it never invokes a shell or accepts a command string. For USB serial, start it with `--serial-port COM5` on Windows or `--serial-port /dev/ttyACM0` on Linux, and set the action's `token`; the protocol is one JSON command and one JSON response per newline. Review the example entries and paths before use. `switch_audio_output` takes one argument and passes it only as an argument to the fixed allowlisted executable. On Windows, run it from a terminal for testing; use Task Scheduler (At log on, with the token set in the task environment) or a reviewed Windows service wrapper for startup. Restrict the listener with the host firewall to the Pi/LAN and use a strong unique token.

## Recovery and troubleshooting

* **Gadget not enumerating:** verify `dtoverlay=dwc2,dr_mode=peripheral` in `/boot/firmware/config.txt`, `modules-load=dwc2` on the one-line `cmdline.txt`, and check `dmesg`, `ls /sys/class/udc`, and the gadget unit logs.
* **No `/dev/hidg0`:** `systemctl status pi-keymux-gadget`; check that `libcomposite` is loaded and `/sys/kernel/config` is mounted.
* **Keyboard not grabbed:** use GUI device selection; check `systemctl status pi-keymux-daemon` and `journalctl -u pi-keymux-daemon -b`. Verify Bluetooth pairing and `evtest` device name/uniq.
* **Lost key / stuck modifier:** use the configured emergency chord (default Ctrl+Alt+Esc) or restart `pi-keymux-daemon`; switches/disconnects release held reports.
* **Invalid config:** restore a previous version in the GUI, or select a `config-*.json` file in `/etc/pi-keymux/backups/` and copy it over `/etc/pi-keymux/config.json`; the daemon keeps its last valid configuration while a replacement is invalid.
* **Web unavailable:** check `systemctl status pi-keymux-web pi-keymux-daemon`, `journalctl -u pi-keymux-web -b`, port 8080 firewall rules, and the configured host/port.
* **PC agent unreachable:** confirm host/port, firewall, shared token, and that the agent returns HTTP on `/action`; test through the Deck Action Test and read its error output.
* **Serial function absent:** enable it in `/etc/default/pi-keymux`, restart the gadget service, and verify `/dev/ttyGS0` on the Pi and the serial interface on the PC.

## Development tests

```sh
python3 -m pip install -e '.[test]'
pytest
```

The automated tests cover config validation, daemon IPC, text typing, mapping, timer/layer/macro behavior, stuck-key release, emergency recovery, HTTP transport, allowlist enforcement, and worker-pool non-blocking behavior. They do not emulate the Pi's UDC, USB host enumeration, Bluetooth stack, configfs permissions, or real keyboard timing; verify those on hardware.

## Uninstall

```sh
sudo ./uninstall.sh
```

This removes the installed application/services and its added module/udev settings, preserves `/etc/pi-keymux` config and backups, and removes the `dwc2` module token from the boot command line. Review the boot files and reboot. The script does not remove OS packages.
