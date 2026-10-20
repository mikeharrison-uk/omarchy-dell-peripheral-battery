# Dell Keyboard & Mouse Battery for Omarchy

An [Omarchy](https://omarchy.org) bar widget that shows the battery level of
**Dell wireless keyboards and mice** connected through a **Dell Secure Link
USB receiver**.

<p><img src="preview.png" alt="Keyboard 100% and mouse 98% indicators in the Omarchy bar" width="330"></p>

This is **not** a laptop battery indicator. Omarchy's built-in power widget
already covers that. This plugin only reports the peripherals paired to the
Secure Link receiver.

Not affiliated with or endorsed by Dell Technologies.

## Compatibility

| Hardware | Status |
|---|---|
| Dell Pro 7 Rechargeable Compact Keyboard & Mouse **KM746**, Secure Link receiver `413c:c080` | Tested |
| Other Dell Secure Link receivers | Untested. See [Other receivers](#other-receivers) |

Requires Omarchy 4 or later (the Quickshell-based Omarchy shell) and
Python 3.10+ (already pulled in by the `omarchy` package). No extra packages are needed.

Bluetooth connections are not supported. The plugin talks to the USB receiver.

## Install

**1. Add the plugin**

```bash
omarchy plugin add https://github.com/mikeharrison-uk/omarchy-dell-peripheral-battery.git --enable
```

**2. Allow your user to read the receiver (one time, needs root)**

The receiver's battery interface is root-only by default. This installs a
udev rule that grants the user logged in at the seat access to that one
interface. Please read the
[script](udev/install-rule.sh) and [rule](udev/70-dell-securelink-battery.rules)
before running them; both are short.

```bash
pkexec ~/.config/omarchy/plugins/io.github.mikeharrison-uk.dell-peripheral-battery/udev/install-rule.sh
```

(`sudo` works too.) The rule applies immediately: no replug, re-pair or
reboot needed. Until it is installed, the widget shows `--` and its tooltip
gives this command.

**Move it** with `omarchy bar move io.github.mikeharrison-uk.dell-peripheral-battery --before omarchy.bluetooth`
(or `--section left|center|right`).

## What it shows

| State | Looks like | Meaning |
|---|---|---|
| Normal | `󰌌 100%` | Fresh reading, 20% or more (theme foreground colour) |
| Low | amber | Below 20% |
| Critical | theme's urgent colour (red) | Below 10% |
| Stale | `󰍽 ~82%`, dimmed | No device activity for 30 min (may be switched off), or the last query failed |
| Unavailable | `󰍾 --`, dimmed | Receiver unplugged, no permission, or no reading yet |

Hover for the device name, charge, connection status and last activity. Click
to refresh immediately. Colours follow the active Omarchy theme.

### Why "stale" exists

The receiver answers battery queries **from its own cache**. A switched-off
mouse still reports its last percentage, and switching a device off produces
no event. So the plugin treats a reading as fresh only if the device has been
active recently, using a read-only listener (see below). A device left
untouched for 30 minutes shows dimmed with `~`. Touch it and it updates
within a second.

## Configuration

Add options to the widget's entry in `~/.config/omarchy/shell.json`:

```json
{ "id": "io.github.mikeharrison-uk.dell-peripheral-battery", "interval": 60, "warningColor": "#e5a50a" }
```

| Key | Default | |
|---|---|---|
| `interval` | `60` | Seconds between receiver queries (minimum 10) |
| `warningColor` | `#e5a50a` | Colour below 20% |
| `criticalColor` | theme `urgent` | Colour below 10% |
| `hideWhenMissing` | `false` | Hide entirely while the receiver is unplugged |

## How it works

`dell_peripheral_battery.py` (Python standard library only) does two jobs:

**Battery query.** Every 60 s it sends HID feature report `0x08` (32 bytes)
to the receiver's interface 02, using `HIDIOCSFEATURE` then `HIDIOCGFEATURE`:

```text
request : 08 10 <slot> 00 … 00              slot 01 = mouse, 02 = keyboard
response: 08 10 <slot> <percent> 78 00 00 00 00 4b 80 00 …
```

A reply is accepted only if the transfer is 32 bytes, the report ID is `0x08`,
the command is `0x10`, the slot matches and the percentage is 0–100. **These
two queries are the only data ever written to the device.** There are no
pairing, configuration or firmware commands in the code.

**Activity listener (`--watch`).** A read-only child process of the bar opens
the same interface and listens for the receiver's status reports
`01 <event> <slot> …`. It uses only the event byte, the slot and, for event
`08`, the battery percentage a device pushes when it connects. Nothing is
logged. In testing, interface 02 carried only these status reports, never
keystrokes or pointer movement. The listener
exits with the shell and is restarted by the widget if it dies. No system
service is installed.

**Robustness.**
- The receiver is found by USB IDs via sysfs on every run, so changing
  `/dev/hidrawN` numbers and unplug/replug are handled.
- Queries are serialised with a lock. Multiple bar instances (one per
  monitor) share one query.
- An unresponsive receiver is backed off: 60 s, doubling, up to 5 min.
- Each run has a 12 s deadline and runs asynchronously, so the bar never
  blocks.
- State lives in `$XDG_RUNTIME_DIR/dell-peripheral-battery/` (tmpfs).

## Permissions and security

The udev rule adds `TAG+="uaccess"` only to the hidraw node whose USB IDs are
`413c:c080` **and** whose interface number is `02`. systemd-logind then gives
the active local user an rw ACL on that single node. The receiver's other
interfaces, which carry your keystrokes, and every other HID device stay
root-only. There are no group changes, no sudoers entries, and nothing runs
as root after setup.

Verify with `getfacl /dev/hidrawN`: only the interface-02 node should list
your user.

## Update

```bash
omarchy plugin update io.github.mikeharrison-uk.dell-peripheral-battery
omarchy restart shell
```

If the release notes say the udev rule changed, re-run `install-rule.sh`.

## Uninstall

```bash
pkexec ~/.config/omarchy/plugins/io.github.mikeharrison-uk.dell-peripheral-battery/udev/uninstall-rule.sh
omarchy plugin remove io.github.mikeharrison-uk.dell-peripheral-battery
omarchy restart shell
```

## Troubleshooting

```bash
cd ~/.config/omarchy/plugins/io.github.mikeharrison-uk.dell-peripheral-battery
python3 -I dell_peripheral_battery.py --plain --force --debug   # live read + raw bytes
```

- `(permission)`: run step 2 of the install.
- `not found`: check `lsusb | grep -i 413c:c080`.
- Always dimmed with `~`: move the mouse or press a key. If it stays dimmed,
  check that the listener is running: `pgrep -af 'dell_peripheral_battery.py --watch'`.
- Shell changes not showing after editing the QML: run `omarchy restart shell`.
  Qt caches compiled components across hot reloads.

The reader also emits Waybar custom-module JSON if you use Waybar elsewhere:
`dell_peripheral_battery.py --waybar keyboard` (or `mouse`).

## Other receivers

Support is defined by one `Receiver(...)` entry in `RECEIVERS` in
`dell_peripheral_battery.py`, plus the USB IDs in the udev rule.

If you own a different Dell Secure Link receiver, please open an issue with:

- the output of `lsusb | grep -i 413c`,
- your keyboard and mouse model numbers.

Please **don't** experiment with other HID writes to your receiver to find
the protocol. Unknown commands can change pairing or device settings. A safe
first test is the documented query above, through `--debug` after adding
your receiver's IDs.

## Development

```bash
python3 -B -m unittest discover -s tests -v
```

The tests fake sysfs and the ioctl layer, so they need no hardware. Use `-B`
when working inside the installed plugin directory: a `__pycache__` written
there triggers a shell plugin reload.

## License

[MIT](LICENSE)
