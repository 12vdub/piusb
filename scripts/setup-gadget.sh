#!/bin/bash
set -euo pipefail

GADGET=/sys/kernel/config/usb_gadget/pi-keymux
SERIAL="${PI_KEYMUX_USB_SERIAL:-0}"
DESC="05010906a10185010507190029e715002501750196e80081028502050c150026ff0319002aff03751095018100c0"

if [[ $EUID -ne 0 ]]; then
  echo "setup-gadget.sh must run as root" >&2
  exit 1
fi
modprobe dwc2
modprobe libcomposite
mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config

# Rebuilding only this named gadget makes repeated setup deterministic. configfs
# directories must be unlinked with rmdir; rm -rf cannot remove their attributes.
if [[ -d "$GADGET" ]]; then
  if [[ -e "$GADGET/UDC" ]] && [[ -n "$(cat "$GADGET/UDC")" ]]; then
  echo "" > "$GADGET/UDC" || true
  fi
  for function in "$GADGET"/configs/c.1/*; do
    [[ -e "$function" || -L "$function" ]] || continue
    rm -f "$function"
  done
  rmdir "$GADGET"/functions/hid.usb0 "$GADGET"/functions/acm.usb0 2>/dev/null || true
  rmdir "$GADGET"/configs/c.1/strings/0x409 "$GADGET"/configs/c.1/strings "$GADGET"/configs/c.1 2>/dev/null || true
  rmdir "$GADGET"/strings/0x409 "$GADGET"/strings 2>/dev/null || true
  rmdir "$GADGET" 2>/dev/null || true
fi
mkdir -p "$GADGET"
mkdir -p "$GADGET/strings/0x409" "$GADGET/configs/c.1/strings/0x409" "$GADGET/functions/hid.usb0"
echo 0x1d6b > "$GADGET/idVendor"
echo 0x0104 > "$GADGET/idProduct"
echo 0x0100 > "$GADGET/bcdDevice"
echo 0x0200 > "$GADGET/bcdUSB"
echo 0xEF > "$GADGET/bDeviceClass"
echo 0x02 > "$GADGET/bDeviceSubClass"
echo 0x01 > "$GADGET/bDeviceProtocol"
echo "PIKM0001" > "$GADGET/strings/0x409/serialnumber"
echo "pi-keymux" > "$GADGET/strings/0x409/manufacturer"
echo "pi-keymux keyboard" > "$GADGET/strings/0x409/product"
echo 120 > "$GADGET/configs/c.1/MaxPower"
echo "pi-keymux keyboard" > "$GADGET/configs/c.1/strings/0x409/configuration"
echo 0 > "$GADGET/functions/hid.usb0/subclass"
echo 0 > "$GADGET/functions/hid.usb0/protocol"
echo 30 > "$GADGET/functions/hid.usb0/report_length"
echo "$DESC" | xxd -r -p > "$GADGET/functions/hid.usb0/report_desc"
ln -s "$GADGET/functions/hid.usb0" "$GADGET/configs/c.1/hid.usb0"

if [[ "$SERIAL" == "1" ]]; then
  mkdir -p "$GADGET/functions/acm.usb0"
  ln -s "$GADGET/functions/acm.usb0" "$GADGET/configs/c.1/acm.usb0"
fi

for _ in $(seq 1 30); do
  UDC="$(find /sys/class/udc -mindepth 1 -maxdepth 1 -printf '%f\n' | head -n1)"
  [[ -n "$UDC" ]] && break
  sleep 1
done
if [[ -z "${UDC:-}" ]]; then
  echo "No USB device controller found; verify dwc2 and peripheral mode in /boot/firmware/config.txt" >&2
  exit 1
fi
echo "$UDC" > "$GADGET/UDC"
udevadm settle || true
echo "pi-keymux USB gadget bound to $UDC"
