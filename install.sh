#!/bin/bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
if [[ $EUID -ne 0 ]]; then
  exec sudo -E "$0" "$@"
fi
if [[ ! -f /etc/os-release ]] || ! grep -q 'Raspberry Pi OS\|Debian GNU/Linux' /etc/os-release; then
  echo "Warning: this installer targets Raspberry Pi OS Bookworm (64-bit)." >&2
fi

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y \
  python3 python3-venv python3-dev build-essential libevdev-dev bluez \
  bluetooth usbutils util-linux xxd

getent group pi-keymux >/dev/null || groupadd --system pi-keymux
if ! id pi-keymux >/dev/null 2>&1; then
  useradd --system --gid pi-keymux --home-dir /var/lib/pi-keymux --create-home --shell /usr/sbin/nologin pi-keymux
fi
usermod -aG input,bluetooth pi-keymux

install -d -o root -g pi-keymux -m 0750 /opt/pi-keymux /etc/pi-keymux
cp -a "$ROOT/pi_keymux" "$ROOT/pyproject.toml" "$ROOT/requirements.txt" "$ROOT/scripts" /opt/pi-keymux/
chown -R root:root /opt/pi-keymux
python3 -m venv /opt/pi-keymux/venv
/opt/pi-keymux/venv/bin/pip install --upgrade pip
/opt/pi-keymux/venv/bin/pip install /opt/pi-keymux
if [[ ! -e /etc/pi-keymux/config.json ]]; then
  install -o root -g pi-keymux -m 0640 "$ROOT/config.json" /etc/pi-keymux/config.json
fi
chown root:pi-keymux /etc/pi-keymux
chmod 0750 /etc/pi-keymux

install -o root -g root -m 0644 "$ROOT/systemd/pi-keymux-gadget.service" /etc/systemd/system/
install -o root -g root -m 0644 "$ROOT/systemd/pi-keymux-daemon.service" /etc/systemd/system/
install -o root -g root -m 0644 "$ROOT/systemd/pi-keymux-web.service" /etc/systemd/system/
install -o root -g root -m 0644 /dev/null /etc/modules-load.d/pi-keymux.conf
printf 'dwc2\nlibcomposite\n' > /etc/modules-load.d/pi-keymux.conf
printf 'SUBSYSTEM=="misc", KERNEL=="hidg*", MODE="0660", GROUP="pi-keymux"\n' > /etc/udev/rules.d/99-pi-keymux.rules
touch /etc/default/pi-keymux
chmod 0644 /etc/default/pi-keymux

# Preserve existing firmware/kernel options and keep our config block idempotent.
python3 - <<'PY'
from pathlib import Path
import json

state_path = Path("/etc/pi-keymux/boot-state.json")
cmdline = Path("/boot/firmware/cmdline.txt")
config = Path("/boot/firmware/config.txt")
original = config.read_text() if config.exists() else ""
lines = original.splitlines()
start, end = "# BEGIN pi-keymux USB peripheral", "# END pi-keymux USB peripheral"
if state_path.exists():
    state = json.loads(state_path.read_text())
else:
    tokens = cmdline.read_text().split() if cmdline.exists() else []
    modules = [token.split("=", 1)[1].split(",") for token in tokens if token.startswith("modules-load=")]
    overlays = [line for line in lines if line.strip().startswith("dtoverlay=dwc2")]
    state = {
        "dwc2_preexisting": any("dwc2" in group for group in modules),
        "original_dwc2_overlay": overlays[0] if overlays else None,
    }

if start in lines:
    begin = lines.index(start)
    finish = lines.index(end, begin + 1) if end in lines[begin + 1:] else begin
    del lines[begin:finish + 1]
overlay_indices = [index for index, line in enumerate(lines) if line.strip().startswith("dtoverlay=dwc2")]
if len(overlay_indices) > 1:
    raise SystemExit("multiple dtoverlay=dwc2 lines found; resolve duplicates before installing pi-keymux")
if overlay_indices:
    lines[overlay_indices[0]] = "dtoverlay=dwc2,dr_mode=peripheral"
else:
    lines.extend([start, "[all]", "dtoverlay=dwc2,dr_mode=peripheral", end])
config.write_text("\n".join(lines).rstrip() + "\n")
state_path.write_text(json.dumps(state) + "\n")

if cmdline.exists():
    tokens = cmdline.read_text().split()
    existing = next((token for token in tokens if token.startswith("modules-load=")), None)
    if existing:
        modules = [module for module in existing.split("=", 1)[1].split(",") if module]
        if "dwc2" not in modules:
            modules.append("dwc2")
        tokens[tokens.index(existing)] = "modules-load=" + ",".join(modules)
    else:
        tokens.append("modules-load=dwc2")
    cmdline.write_text(" ".join(tokens) + "\n")
PY

udevadm control --reload-rules
systemctl daemon-reload
systemctl enable pi-keymux-gadget.service pi-keymux-daemon.service pi-keymux-web.service
systemctl enable bluetooth.service
echo
echo "pi-keymux installed. Reboot is required for dwc2 peripheral-mode boot configuration."
echo "Next steps:"
echo "  1. Reboot, then pair your Bluetooth keyboard with: bluetoothctl"
echo "  2. Open http://<pi-address>:8080 and select the Bluetooth keyboard."
echo "  3. Connect the Pi USB-C data port to the PC and verify /dev/hidg0."
echo "  4. Optional: set PI_KEYMUX_USB_SERIAL=1 in /etc/default/pi-keymux and restart the gadget service."
echo "  5. Optional: configure web.password_hash in /etc/pi-keymux/config.json (see README)."
