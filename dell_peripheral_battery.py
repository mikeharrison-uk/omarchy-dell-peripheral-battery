#!/usr/bin/env python3
"""Battery reader for Dell Secure Link receivers (Dell Pro 7 KM746).

Sends only the verified battery feature-report query (report 0x08,
command 0x10) for each known device slot, validates the reply and prints
JSON for the Omarchy bar widget (or a single Waybar-style module).

The receiver answers that query from its own cache even when a device is
switched off, so freshness comes from device activity: `--watch` listens
(read-only) for the receiver's status input reports and records when each
device was last heard from.

Standard library only. No pairing, settings or firmware commands exist in
this file, by design.
"""

import argparse
import contextlib
import errno
import fcntl
import json
import os
import select
import signal
import sys
import time
from dataclasses import dataclass

# --- Hardware definitions -------------------------------------------------
# To support another Dell receiver, add a Receiver entry here once its
# battery query has been verified on real hardware.


@dataclass(frozen=True)
class Peripheral:
    key: str
    slot: int
    name: str
    icon: str
    icon_off: str


@dataclass(frozen=True)
class Receiver:
    name: str
    vendor_id: int
    product_id: int
    interface: int
    report_id: int
    battery_command: int
    report_size: int
    peripherals: tuple


KEYBOARD_ICON, KEYBOARD_OFF_ICON = "\U000f030c", "\U000f0310"  # nf-md-keyboard(_off)
MOUSE_ICON, MOUSE_OFF_ICON = "\U000f037d", "\U000f037e"  # nf-md-mouse(_off)

RECEIVERS = (
    Receiver(
        name="Dell Secure Link receiver",
        vendor_id=0x413C,
        product_id=0xC080,
        interface=2,
        report_id=0x08,
        battery_command=0x10,
        report_size=32,
        peripherals=(
            Peripheral("keyboard", 2, "Dell Pro 7 KM746 Keyboard", KEYBOARD_ICON, KEYBOARD_OFF_ICON),
            Peripheral("mouse", 1, "Dell Pro 7 KM746 Mouse", MOUSE_ICON, MOUSE_OFF_ICON),
        ),
    ),
)

# --- Tunables -------------------------------------------------------------

WARNING_BELOW = 20
CRITICAL_BELOW = 10
REUSE_SECONDS = 20  # several bar instances polling together share one query
ACTIVE_WINDOW_SECONDS = 30 * 60  # no activity for longer than this: reading is stale
STALE_MAX_SECONDS = 30 * 60  # after failed queries, keep showing the old value this long
SEEN_WRITE_SECONDS = 10  # throttle activity timestamps written by --watch
STATUS_REPORT_ID = 0x01  # receiver input reports: 01 <event> <slot> ...
BATTERY_EVENT = 0x08  # 01 08 <slot> <percent> ... pushed by a device on connect
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 5 * 60
DEADLINE_SECONDS = 12  # whole-run budget; the kernel bounds each USB transfer at 5 s

SYSFS_HIDRAW = "/sys/class/hidraw"
UDEV_INSTALLER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "udev", "install-rule.sh")
DEV_ROOT = "/dev"

# Errors meaning "the receiver itself is not answering" (as opposed to one
# peripheral being asleep or switched off).
RECEIVER_ERRNOS = {errno.ETIMEDOUT, errno.ENODEV, errno.ESHUTDOWN, errno.EIO}


class InvalidResponse(Exception):
    pass


class Deadline(Exception):
    pass


# --- HID access -----------------------------------------------------------


def _hid_ioc(nr, size):
    # _IOC(_IOC_READ | _IOC_WRITE, 'H', nr, size), as in linux/hidraw.h
    return 0xC0000000 | (size << 16) | (ord("H") << 8) | nr


def hidiocsfeature(size):
    return _hid_ioc(0x06, size)


def hidiocgfeature(size):
    return _hid_ioc(0x07, size)


def _read_text(path):
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def hidraw_identity(sysfs_root, node):
    """Return (vendor_id, product_id, interface) for a hidraw node, or None."""
    hid_dev = os.path.realpath(os.path.join(sysfs_root, node, "device"))
    uevent = _read_text(os.path.join(hid_dev, "uevent")) or ""
    hid_id = next((line[7:] for line in uevent.splitlines() if line.startswith("HID_ID=")), None)
    interface = _read_text(os.path.join(os.path.dirname(hid_dev), "bInterfaceNumber"))
    if not hid_id or interface is None:
        return None
    try:
        bus, vendor, product = (int(part, 16) for part in hid_id.split(":"))
        if bus != 0x03:  # BUS_USB
            return None
        return vendor, product, int(interface, 16)
    except ValueError:
        return None


def find_receiver(sysfs_root=SYSFS_HIDRAW, dev_root=DEV_ROOT):
    """Locate the first supported receiver; returns (Receiver, devnode) or None."""
    try:
        nodes = sorted(os.listdir(sysfs_root))
    except OSError:
        return None
    for node in nodes:
        identity = hidraw_identity(sysfs_root, node)
        if identity is None:
            continue
        for receiver in RECEIVERS:
            if identity == (receiver.vendor_id, receiver.product_id, receiver.interface):
                return receiver, os.path.join(dev_root, node)
    return None


def build_request(receiver, slot):
    request = bytearray(receiver.report_size)
    request[0] = receiver.report_id
    request[1] = receiver.battery_command
    request[2] = slot
    return request


def parse_response(receiver, slot, response, received):
    if received != receiver.report_size or len(response) != receiver.report_size:
        raise InvalidResponse(f"unexpected length {received}")
    if response[0] != receiver.report_id:
        raise InvalidResponse(f"unexpected report id 0x{response[0]:02x}")
    if response[1] != receiver.battery_command:
        raise InvalidResponse(f"unexpected command 0x{response[1]:02x}")
    if response[2] != slot:
        raise InvalidResponse(f"unexpected slot 0x{response[2]:02x}")
    if response[3] > 100:
        raise InvalidResponse(f"percentage out of range ({response[3]})")
    return response[3]


def query_battery(fd, receiver, slot, ioctl=fcntl.ioctl):
    """Send the verified battery query for one slot. Returns (percent, raw bytes)."""
    request = build_request(receiver, slot)
    sent = ioctl(fd, hidiocsfeature(receiver.report_size), request, True)
    if sent != receiver.report_size:
        raise InvalidResponse(f"short write ({sent} bytes)")
    response = bytearray(receiver.report_size)
    response[0] = receiver.report_id
    received = ioctl(fd, hidiocgfeature(receiver.report_size), response, True)
    return parse_response(receiver, slot, response, received), bytes(response)


# --- State (cache + backoff) ----------------------------------------------


def state_dir():
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/dell-peripheral-battery-{os.getuid()}"
    return os.path.join(base, "dell-peripheral-battery")


def load_state(path):
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def default_state_path():
    directory = state_dir()
    os.makedirs(directory, mode=0o700, exist_ok=True)
    return os.path.join(directory, "state.json")


@contextlib.contextmanager
def locked_state(path):
    """Yield the state dict under an exclusive lock, then save it."""
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state(path)
        yield state
        save_state(path, state)


def save_state(path, state):
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# --- Core -----------------------------------------------------------------


def level_for(percentage):
    if percentage is None:
        return "unavailable"
    if percentage < CRITICAL_BELOW:
        return "critical"
    if percentage < WARNING_BELOW:
        return "warning"
    return "normal"


def _poll_receiver(receiver, node, state, now, ioctl, opener, debug):
    """Query every slot, updating `state` in place. Returns receiver status."""
    try:
        fd = opener(node, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
    except PermissionError:
        return "permission"
    except FileNotFoundError:
        return "missing"
    except OSError as error:
        return "unresponsive" if error.errno in RECEIVER_ERRNOS else "error"

    devices = state.setdefault("devices", {})
    status = "ok"
    try:
        for peripheral in receiver.peripherals:
            entry = devices.setdefault(peripheral.key, {})
            try:
                percentage, raw = query_battery(fd, receiver, peripheral.slot, ioctl)
            except InvalidResponse as error:
                entry["error"] = str(error)
                continue
            except OSError as error:
                entry["error"] = os.strerror(error.errno) if error.errno else str(error)
                if error.errno in RECEIVER_ERRNOS:
                    status = "unresponsive"
                    break  # don't keep hammering a receiver that isn't answering
                continue
            if debug:
                print(f"slot {peripheral.slot} ({peripheral.key}): {raw.hex(' ')}", file=sys.stderr)
            entry.update(percentage=percentage, time=now)
            entry.pop("error", None)
    finally:
        os.close(fd)
    return status


def read_batteries(now=None, sysfs_root=SYSFS_HIDRAW, dev_root=DEV_ROOT, state_path=None,
                   ioctl=fcntl.ioctl, opener=os.open, force=False, debug=False):
    """Return a result dict describing the receiver and each peripheral."""
    now = time.time() if now is None else now
    found = find_receiver(sysfs_root, dev_root)
    receiver, node = found if found else (RECEIVERS[0], None)

    state_path = state_path or default_state_path()

    # Serialise all receiver access across processes (one bar per monitor).
    with locked_state(state_path) as state:
        if state.get("node") != node:
            state.pop("backoff_until", None)
            state.pop("failures", None)
        state["node"] = node

        if node is None:
            status = "missing"
        elif not force and now - state.get("polled", 0) < REUSE_SECONDS and state.get("status") == "ok":
            status = "ok"
        elif not force and now < state.get("backoff_until", 0):
            status = "backoff"
        else:
            status = _poll_receiver(receiver, node, state, now, ioctl, opener, debug)
            state["polled"] = now
            state["status"] = status
            if status == "unresponsive":
                failures = state.get("failures", 0) + 1
                state["failures"] = failures
                state["backoff_until"] = now + min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (failures - 1))
            else:
                state.pop("failures", None)
                state.pop("backoff_until", None)

    devices = []
    for peripheral in receiver.peripherals:
        entry = state.get("devices", {}).get(peripheral.key, {})
        devices.append(describe(peripheral, entry, status, node, state, now))
    return {
        "receiver": {"name": receiver.name, "node": node, "status": status},
        "devices": devices,
    }


def _ago(seconds):
    seconds = int(max(0, seconds))
    if seconds < 90:
        return f"{seconds} s ago"
    return f"{seconds // 60} min ago"


def describe(peripheral, entry, receiver_status, node, state, now):
    reading_time = entry.get("time")
    percentage = entry.get("percentage")
    age = None if reading_time is None else now - reading_time
    polled = state.get("polled", 0)

    seen = entry.get("seen")
    idle = None if seen is None else now - seen

    # The receiver answered in the latest poll, but it answers from cache even
    # for a device that is off, so only recent device activity makes it fresh.
    answered = receiver_status == "ok" and reading_time is not None and reading_time >= polled
    if answered and idle is not None and idle <= ACTIVE_WINDOW_SECONDS:
        status = "ok"
    elif answered:
        status = "stale"
    elif age is not None and age <= STALE_MAX_SECONDS and receiver_status != "missing":
        status = "stale"
    else:
        status = "unavailable"
        percentage = None

    reasons = {
        "missing": "Secure Link receiver not found",
        "permission": f"No permission to open {node}.\nOne-time setup: pkexec {UDEV_INSTALLER}",
        "unresponsive": "Receiver not responding (backing off)",
        "backoff": "Receiver not responding (retrying shortly)",
        "error": "Receiver could not be opened",
    }
    if status == "ok":
        connection = f"Connected via Secure Link receiver (active {_ago(idle)})"
    elif answered and idle is None:
        connection = "No activity seen yet (use the device to confirm it is on)"
    elif answered:
        connection = f"No activity for {_ago(idle)[:-4]} (may be switched off)"
    elif receiver_status in reasons:
        connection = reasons[receiver_status]
    else:
        connection = "Not responding (switched off, asleep or out of range)"

    level = level_for(percentage)
    if status == "ok":
        text = f"{peripheral.icon} {percentage}%"
    elif status == "stale":
        text = f"{peripheral.icon} ~{percentage}%"
    else:
        text = f"{peripheral.icon_off} --"

    lines = [peripheral.name]
    if status == "ok":
        lines.append(f"Charge: {percentage}%")
    elif answered:
        lines.append(f"Charge: {percentage}% (stale: last value the device reported)")
    elif status == "stale":
        lines.append(f"Charge: {percentage}% (stale, last read {_ago(age)})")
    else:
        lines.append("Charge: unknown")
    lines.append(f"Status: {connection}")
    if status == "ok":
        lines.append(f"Updated: {time.strftime('%H:%M:%S', time.localtime(reading_time))}")

    return {
        "key": peripheral.key,
        "name": peripheral.name,
        "status": status,
        "percentage": percentage,
        "age": None if age is None else round(age),
        "level": level,
        "text": text,
        "tooltip": "\n".join(lines),
        "class": [peripheral.key, status, level],
    }


# --- Activity listener (read-only) ----------------------------------------


def parse_status_report(receiver, report):
    """Return (peripheral, event, percent or None) for a receiver status report."""
    if len(report) < 4 or report[0] != STATUS_REPORT_ID:
        return None
    peripheral = next((p for p in receiver.peripherals if p.slot == report[2]), None)
    if peripheral is None:
        return None
    percent = report[3] if report[1] == BATTERY_EVENT and report[3] <= 100 else None
    return peripheral, report[1], percent


def record_activity(state_path, receiver, report, now, written):
    """Record one status report. Returns True when the bar should refresh."""
    parsed = parse_status_report(receiver, report)
    if parsed is None:
        return False
    peripheral, _event, percent = parsed
    if percent is None and now - written.get(peripheral.key, 0) < SEEN_WRITE_SECONDS:
        return False
    written[peripheral.key] = now
    with locked_state(state_path) as state:
        entry = state.setdefault("devices", {}).setdefault(peripheral.key, {})
        seen = entry.get("seen")
        was_idle = seen is None or now - seen > ACTIVE_WINDOW_SECONDS
        entry["seen"] = now
        if percent is not None:
            entry.update(percentage=percent, time=now)
            entry.pop("error", None)
    return was_idle or percent is not None


def watch():
    """Listen for receiver status reports until the parent process goes away."""
    state_path = default_state_path()
    parent = os.getppid()
    written = {}
    while os.getppid() == parent:
        found = find_receiver()
        if found is None:
            time.sleep(10)
            continue
        receiver, node = found
        try:
            fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            time.sleep(30)
            continue
        try:
            while os.getppid() == parent:
                if not select.select([fd], [], [], 30)[0]:
                    continue
                try:
                    report = os.read(fd, 64)
                except BlockingIOError:
                    continue
                if not report:
                    break
                if record_activity(state_path, receiver, report, time.time(), written):
                    print("changed", flush=True)
        except OSError:
            pass  # receiver unplugged; rediscover below
        finally:
            os.close(fd)
        print("changed", flush=True)
        time.sleep(2)


# --- CLI ------------------------------------------------------------------


def _on_deadline(signum, frame):
    raise Deadline()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read Dell Secure Link keyboard/mouse battery levels.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--json", action="store_true", help="full JSON for the Omarchy bar widget (default)")
    group.add_argument("--waybar", metavar="DEVICE", choices=["keyboard", "mouse"],
                       help="single Waybar custom-module JSON object for one device")
    group.add_argument("--plain", action="store_true", help="human-readable summary")
    group.add_argument("--watch", action="store_true",
                       help="listen (read-only) for device activity; prints 'changed' lines")
    parser.add_argument("--force", action="store_true", help="ignore cache reuse and backoff")
    parser.add_argument("--debug", action="store_true", help="print raw responses to stderr")
    args = parser.parse_args(argv)

    if args.watch:
        try:
            watch()
        except (BrokenPipeError, KeyboardInterrupt):
            pass
        return 0

    signal.signal(signal.SIGALRM, _on_deadline)
    signal.alarm(DEADLINE_SECONDS)
    try:
        result = read_batteries(force=args.force, debug=args.debug)
    except Deadline:
        result = None
    finally:
        signal.alarm(0)

    if result is None:
        print(json.dumps({"error": "timed out"}))
        return 1

    if args.waybar:
        device = next(d for d in result["devices"] if d["key"] == args.waybar)
        out = {k: device[k] for k in ("text", "tooltip", "class")}
        if device["percentage"] is not None:
            out["percentage"] = device["percentage"]
        print(json.dumps(out, ensure_ascii=False))
    elif args.plain:
        receiver = result["receiver"]
        print(f"{receiver['name']}: {receiver['node'] or 'not found'} ({receiver['status']})")
        for device in result["devices"]:
            pct = "--" if device["percentage"] is None else f"{device['percentage']}%"
            print(f"  {device['name']}: {pct} [{device['status']}, {device['level']}]")
    else:
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
