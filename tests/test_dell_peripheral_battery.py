"""Unit tests for dell_peripheral_battery.py. No hardware access: sysfs and ioctl are faked.

Run: python3 -B -m unittest discover -s tests   (from the plugin directory)
"""

import errno
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dell_peripheral_battery as db  # noqa: E402

RECEIVER = db.RECEIVERS[0]
SET = db.hidiocsfeature(32)
GET = db.hidiocgfeature(32)


def make_sysfs(root, nodes):
    """nodes: {name: (hid_id, interface)} -> fake /sys/class/hidraw tree."""
    hidraw = os.path.join(root, "class", "hidraw")
    os.makedirs(hidraw)
    for index, (name, (hid_id, iface)) in enumerate(nodes.items()):
        intf = os.path.join(root, "devices", f"usb1:1.{index}")
        hid = os.path.join(intf, f"{hid_id}.{index:04X}")
        os.makedirs(hid)
        with open(os.path.join(intf, "bInterfaceNumber"), "w") as f:
            f.write(f"{iface:02x}\n")
        with open(os.path.join(hid, "uevent"), "w") as f:
            f.write(f"DRIVER=hid-generic\nHID_ID={hid_id}\n")
        os.makedirs(os.path.join(hidraw, name))
        os.symlink(hid, os.path.join(hidraw, name, "device"))
    return hidraw


DELL = "0003:0000413C:0000C080"


class FakeReceiver:
    """Mimics the verified receiver: SET stores the request, GET answers it."""

    def __init__(self, levels, fail=None, corrupt=None):
        self.levels = levels  # slot -> percent
        self.fail = fail or {}  # slot -> errno raised on SET
        self.corrupt = corrupt or {}  # slot -> callable(bytearray)
        self.pending = None
        self.calls = []

    def __call__(self, fd, request, buf, mutate):
        self.calls.append((request, bytes(buf[:3])))
        if request == SET:
            slot = buf[2]
            if slot in self.fail:
                raise OSError(self.fail[slot], os.strerror(self.fail[slot]))
            assert bytes(buf[3:]) == bytes(29), "request payload must be zero-padded"
            self.pending = slot
            return 32
        if request == GET:
            slot = self.pending
            buf[:] = bytearray(32)
            buf[0:5] = bytes([0x08, 0x10, slot, self.levels[slot], 0x78])
            buf[9:11] = b"\x4b\x80"
            if slot in self.corrupt:
                self.corrupt[slot](buf)
            return 32
        raise AssertionError(f"unexpected ioctl 0x{request:x}")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.state = os.path.join(self.root, "state.json")
        self.opened = []

    def tearDown(self):
        self.tmp.cleanup()

    def opener(self, path, flags):
        self.opened.append(path)
        return os.open(os.devnull, os.O_RDONLY)

    def sysfs(self, nodes=None):
        nodes = nodes or {
            "hidraw0": (DELL, 0), "hidraw1": (DELL, 1), "hidraw5": (DELL, 2),
            "hidraw3": (DELL, 3), "hidraw4": ("0003:0000056A:0000503F", 2),
        }
        return make_sysfs(self.root, nodes)

    def read(self, fake, now=1000.0, sysfs=None, **kw):
        return db.read_batteries(now=now, sysfs_root=sysfs or self.hidraw, dev_root="/dev",
                                 state_path=self.state, ioctl=fake, opener=self.opener, **kw)

    def device(self, result, key):
        return next(d for d in result["devices"] if d["key"] == key)

    def activity(self, now, *slots, event=0x06, value=0x01):
        written = {}
        return [db.record_activity(self.state, RECEIVER, bytes([0x01, event, slot, value, 0x02]) + bytes(27),
                                   now, written) for slot in slots]


class Discovery(Base):
    def test_finds_interface_two_regardless_of_node_number(self):
        hidraw = self.sysfs()
        self.assertEqual(db.find_receiver(hidraw, "/dev"), (RECEIVER, "/dev/hidraw5"))

    def test_ignores_other_vendors_and_interfaces(self):
        hidraw = self.sysfs({"hidraw0": (DELL, 0), "hidraw1": ("0003:0000056A:0000503F", 2),
                             "hidraw2": ("0005:0000413C:0000C080", 2)})  # bluetooth bus
        self.assertIsNone(db.find_receiver(hidraw, "/dev"))

    def test_missing_sysfs(self):
        self.assertIsNone(db.find_receiver(os.path.join(self.root, "nope"), "/dev"))


class Protocol(Base):
    def test_request_bytes_match_verified_query(self):
        self.assertEqual(db.build_request(RECEIVER, 1).hex(" "), "08 10 01" + " 00" * 29)
        self.assertEqual(db.build_request(RECEIVER, 2).hex(" "), "08 10 02" + " 00" * 29)

    def test_ioctl_numbers(self):
        self.assertEqual(SET, 0xC0204806)
        self.assertEqual(GET, 0xC0204807)

    def test_parses_reference_responses(self):
        mouse = bytes.fromhex("08 10 01 52 78 00 00 00 00 4b 80" + " 00" * 21)
        keyboard = bytes.fromhex("08 10 02 64 78 00 00 00 00 4b 80" + " 00" * 21)
        self.assertEqual(db.parse_response(RECEIVER, 1, bytearray(mouse), 32), 82)
        self.assertEqual(db.parse_response(RECEIVER, 2, bytearray(keyboard), 32), 100)

    def test_rejects_invalid_responses(self):
        good = bytearray.fromhex("08 10 01 52" + " 00" * 28)
        cases = {
            "length": (good, 16),
            "report id": (bytearray([0x09]) + good[1:], 32),
            "command": (good[:1] + bytearray([0x11]) + good[2:], 32),
            "slot": (good[:2] + bytearray([0x02]) + good[3:], 32),
            "range": (good[:3] + bytearray([101]) + good[4:], 32),
        }
        for label, (buf, received) in cases.items():
            with self.subTest(label), self.assertRaises(db.InvalidResponse):
                db.parse_response(RECEIVER, 1, buf, received)


class Reading(Base):
    def setUp(self):
        super().setUp()
        self.hidraw = self.sysfs()

    def test_fresh_readings(self):
        self.activity(990, 1, 2)
        fake = FakeReceiver({1: 82, 2: 100})
        result = self.read(fake)
        self.assertEqual(result["receiver"]["status"], "ok")
        self.assertEqual(self.opened, ["/dev/hidraw5"])
        kb, mouse = self.device(result, "keyboard"), self.device(result, "mouse")
        self.assertEqual((kb["percentage"], kb["status"], kb["level"]), (100, "ok", "normal"))
        self.assertEqual((mouse["percentage"], mouse["status"]), (82, "ok"))
        self.assertTrue(kb["text"].endswith(" 100%"))
        self.assertIn("Connected", kb["tooltip"])
        # Only the two verified queries: SET+GET per slot, nothing else.
        self.assertEqual([c[0] for c in fake.calls], [SET, GET, SET, GET])

    def test_levels(self):
        for pct, level in [(100, "normal"), (20, "normal"), (19, "warning"), (10, "warning"),
                           (9, "critical"), (0, "critical")]:
            with self.subTest(pct):
                self.assertEqual(db.level_for(pct), level)

    def test_concurrent_instances_reuse_recent_poll(self):
        self.activity(990, 1, 2)
        fake = FakeReceiver({1: 82, 2: 100})
        self.read(fake, now=1000)
        result = self.read(fake, now=1000 + db.REUSE_SECONDS - 1)
        self.assertEqual(len(fake.calls), 4)
        self.assertEqual(self.device(result, "mouse")["status"], "ok")
        self.read(fake, now=1000 + db.REUSE_SECONDS + 1)
        self.assertEqual(len(fake.calls), 8)

    def test_query_failure_marks_last_value_stale_then_unavailable(self):
        self.activity(1050, 1, 2)
        self.read(FakeReceiver({1: 82, 2: 100}), now=1000)
        off = FakeReceiver({1: 82, 2: 100}, fail={1: errno.EPIPE})
        result = self.read(off, now=1100)
        mouse = self.device(result, "mouse")
        self.assertEqual((mouse["status"], mouse["percentage"]), ("stale", 82))
        self.assertIn("~82%", mouse["text"])
        self.assertIn("stale", mouse["tooltip"])
        self.assertEqual(self.device(result, "keyboard")["status"], "ok")

        result = self.read(off, now=1000 + db.STALE_MAX_SECONDS + 60)
        mouse = self.device(result, "mouse")
        self.assertEqual((mouse["status"], mouse["percentage"], mouse["level"]),
                         ("unavailable", None, "unavailable"))
        self.assertTrue(mouse["text"].endswith(" --"))

    def test_invalid_response_is_not_accepted(self):
        bad = FakeReceiver({1: 82, 2: 100}, corrupt={2: lambda b: b.__setitem__(2, 0x01)})
        kb = self.device(self.read(bad), "keyboard")
        self.assertEqual((kb["status"], kb["percentage"]), ("unavailable", None))

    def test_unresponsive_receiver_backs_off(self):
        dead = FakeReceiver({1: 82, 2: 100}, fail={1: errno.ETIMEDOUT, 2: errno.ETIMEDOUT})
        result = self.read(dead, now=1000)
        self.assertEqual(result["receiver"]["status"], "unresponsive")
        self.assertEqual(len(dead.calls), 1, "must stop after the receiver times out")
        result = self.read(dead, now=1030)
        self.assertEqual(result["receiver"]["status"], "backoff")
        self.assertEqual(len(dead.calls), 1)
        self.read(dead, now=1000 + db.BACKOFF_BASE_SECONDS + 1)
        self.assertEqual(len(dead.calls), 2)
        # second failure doubles the backoff
        self.assertEqual(self.read(dead, now=1000 + db.BACKOFF_BASE_SECONDS * 2.5)["receiver"]["status"], "backoff")

    def test_permission_denied(self):
        def denied(path, flags):
            raise PermissionError(errno.EACCES, "denied")
        fake = FakeReceiver({1: 82, 2: 100})
        result = db.read_batteries(now=1000, sysfs_root=self.hidraw, dev_root="/dev",
                                   state_path=self.state, ioctl=fake, opener=denied)
        self.assertEqual(result["receiver"]["status"], "permission")
        self.assertIn("udev", self.device(result, "keyboard")["tooltip"])
        self.assertEqual(fake.calls, [])

    def test_receiver_unplugged(self):
        self.read(FakeReceiver({1: 82, 2: 100}), now=1000)
        empty = os.path.join(self.root, "empty")
        os.makedirs(empty)
        fake = FakeReceiver({1: 82, 2: 100})
        result = self.read(fake, now=1100, sysfs=empty)
        self.assertEqual(result["receiver"]["status"], "missing")
        self.assertEqual(fake.calls, [])
        for d in result["devices"]:
            self.assertEqual((d["status"], d["percentage"]), ("unavailable", None))
            self.assertIn("not found", d["tooltip"])

    def test_corrupt_state_file_is_ignored(self):
        with open(self.state, "w") as f:
            f.write("{not json")
        self.assertEqual(self.read(FakeReceiver({1: 5, 2: 15}))["receiver"]["status"], "ok")


class Activity(Base):
    """The receiver answers from cache for a switched-off device; activity decides freshness."""

    def setUp(self):
        super().setUp()
        self.hidraw = self.sysfs()

    def test_answer_without_activity_is_stale(self):
        mouse = self.device(self.read(FakeReceiver({1: 82, 2: 100})), "mouse")
        self.assertEqual((mouse["status"], mouse["percentage"]), ("stale", 82))
        self.assertIn("~82%", mouse["text"])
        self.assertIn("No activity seen yet", mouse["tooltip"])

    def test_inactive_device_goes_stale(self):
        self.activity(1000, 1, 2)
        later = 1000 + db.ACTIVE_WINDOW_SECONDS + 120
        self.activity(later - 5, 2)  # keyboard still in use, mouse switched off
        result = self.read(FakeReceiver({1: 82, 2: 100}), now=later)
        self.assertEqual(self.device(result, "keyboard")["status"], "ok")
        mouse = self.device(result, "mouse")
        self.assertEqual(mouse["status"], "stale")
        self.assertIn("may be switched off", mouse["tooltip"])

    def test_battery_push_is_recorded_as_fresh_reading(self):
        self.read(FakeReceiver({1: 82, 2: 100}), now=1000)
        changed = self.activity(1005, 1, event=db.BATTERY_EVENT, value=15)
        self.assertEqual(changed, [True])
        mouse = self.device(self.read(FakeReceiver({1: 82, 2: 100}), now=1010), "mouse")
        self.assertEqual((mouse["status"], mouse["percentage"], mouse["level"]), ("ok", 15, "warning"))

    def test_activity_writes_are_throttled_and_report_wakeups(self):
        written = {}
        link = bytes([0x01, 0x06, 0x01, 0x01, 0x02])
        self.assertTrue(db.record_activity(self.state, RECEIVER, link, 1000, written))
        self.assertFalse(db.record_activity(self.state, RECEIVER, link, 1003, written))
        self.assertFalse(db.record_activity(self.state, RECEIVER, link, 1000 + db.SEEN_WRITE_SECONDS, written))

    def test_ignores_unrelated_reports(self):
        for report in (bytes([0x08, 0x10, 0x01, 0x52]), bytes([0x01, 0x06, 0x07, 0x01]), b"\x01\x06"):
            with self.subTest(report.hex()):
                self.assertIsNone(db.parse_status_report(RECEIVER, report))
        self.assertIsNone(db.parse_status_report(RECEIVER, bytes([0x01, 0x08, 0x01, 0xC8]))[2])


if __name__ == "__main__":
    unittest.main()
