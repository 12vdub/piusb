#!/bin/bash
set -euo pipefail
if [[ $EUID -ne 0 ]]; then
  exec sudo -E "$0" "$@"
fi
systemctl disable --now pi-keymux-web.service pi-keymux-daemon.service pi-keymux-gadget.service 2>/dev/null || true
systemctl daemon-reload
/opt/pi-keymux/scripts/teardown-gadget.sh 2>/dev/null || true
rm -f /etc/systemd/system/pi-keymux-gadget.service \
  /etc/systemd/system/pi-keymux-daemon.service \
  /etc/systemd/system/pi-keymux-web.service \
  /etc/modules-load.d/pi-keymux.conf \
  /etc/udev/rules.d/99-pi-keymux.rules \
  /etc/default/pi-keymux
rm -rf /opt/pi-keymux
if getent passwd pi-keymux >/dev/null; then userdel pi-keymux || true; fi
if getent group pi-keymux >/dev/null; then groupdel pi-keymux || true; fi
udevadm control --reload-rules || true

python3 - <<'PY'
from pathlib import Path
import json

state_path = Path("/etc/pi-keymux/boot-state.json")
try:
    preserve_dwc2 = bool(json.loads(state_path.read_text()).get("dwc2_preexisting"))
except (OSError, json.JSONDecodeError):
    preserve_dwc2 = False
config = Path("/boot/firmware/config.txt")
if config.exists():
    lines = config.read_text().splitlines()
    if "# BEGIN pi-keymux USB peripheral" in lines:
        begin = lines.index("# BEGIN pi-keymux USB peripheral")
        finish = lines.index("# END pi-keymux USB peripheral", begin + 1)
        del lines[begin:finish + 1]
    original_overlay = None
    try:
        original_overlay = json.loads(state_path.read_text()).get("original_dwc2_overlay")
    except (OSError, json.JSONDecodeError):
        pass
    if original_overlay:
        try:
            index = lines.index("dtoverlay=dwc2,dr_mode=peripheral")
            lines[index] = original_overlay
        except ValueError:
            pass
    config.write_text("\n".join(lines).rstrip() + "\n")

cmdline = Path("/boot/firmware/cmdline.txt")
if cmdline.exists():
    tokens = cmdline.read_text().split()
    revised = []
    for token in tokens:
        if token.startswith("modules-load="):
            modules = token.split("=", 1)[1].split(",")
            if not preserve_dwc2:
                modules = [name for name in modules if name != "dwc2"]
            if modules:
                revised.append("modules-load=" + ",".join(modules))
        else:
            revised.append(token)
    cmdline.write_text(" ".join(revised) + "\n")
PY
rm -f /etc/pi-keymux/boot-state.json

echo "pi-keymux removed. Configuration/backups in /etc/pi-keymux were preserved."
echo "Review /boot/firmware/config.txt and cmdline.txt, then reboot. Remove /etc/pi-keymux manually if desired."
