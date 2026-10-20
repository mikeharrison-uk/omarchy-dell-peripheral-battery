#!/bin/sh
# Remove the udev rule and restore default (root-only) permissions.
# Run as root: pkexec ./uninstall-rule.sh   (or sudo)
set -eu
rm -f /etc/udev/rules.d/70-dell-securelink-battery.rules
udevadm control --reload-rules
for node in /sys/class/hidraw/hidraw*; do
  case "$(cat "$node/device/uevent" 2>/dev/null)" in
    *HID_ID=0003:0000413C:0000C080*) udevadm trigger --action=change "$node" ;;
  esac
done
udevadm settle --timeout=5
