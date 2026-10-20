#!/bin/sh
# Install the udev rule and re-apply it to the receiver's hidraw nodes only.
# Run as root: pkexec ./install-rule.sh   (or sudo)
set -eu
here=$(dirname "$(readlink -f "$0")")
install -m 0644 "$here/70-dell-securelink-battery.rules" /etc/udev/rules.d/70-dell-securelink-battery.rules
udevadm control --reload-rules
# A "change" event on the hidraw nodes re-evaluates permissions; it does not
# reset, re-enumerate or re-pair the receiver or its input devices.
for node in /sys/class/hidraw/hidraw*; do
  case "$(cat "$node/device/uevent" 2>/dev/null)" in
    *HID_ID=0003:0000413C:0000C080*) udevadm trigger --action=change "$node" ;;
  esac
done
udevadm settle --timeout=5
