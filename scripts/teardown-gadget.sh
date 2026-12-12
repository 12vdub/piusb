#!/bin/bash
set -euo pipefail
GADGET=/sys/kernel/config/usb_gadget/pi-keymux
if [[ $EUID -ne 0 ]]; then
  echo "teardown-gadget.sh must run as root" >&2
  exit 1
fi
[[ -d "$GADGET" ]] || exit 0
if [[ -e "$GADGET/UDC" ]] && [[ -n "$(cat "$GADGET/UDC")" ]]; then
  echo "" > "$GADGET/UDC" || true
fi
for function in "$GADGET"/configs/c.1/*; do
  [[ -e "$function" || -L "$function" ]] || continue
  rm -f "$function"
done
rmdir "$GADGET"/functions/hid.usb0 "$GADGET"/functions/acm.usb0 2>/dev/null || true
rmdir "$GADGET"/configs/c.1/strings/0x409 "$GADGET"/configs/c.1/strings "$GADGET"/configs/c.1 2>/dev/null || true
rmdir "$GADGET"/strings/0x409 "$GADGET"/strings "$GADGET" 2>/dev/null || true
