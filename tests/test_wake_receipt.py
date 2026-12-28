import json
import os
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import wake_receipt as wr

FIXTURE = ROOT / "fixtures/dock-cycle"
KEYBOARD = wr.Device(1, 5, "2.3", "046d", "c31c", "USB Keyboard")
BOOT = "11111111-2222-3333-4444-555555555555"
BEFORE = wr.Snapshot(1_000_001, BOOT, {1: "controller:usb2"}, [KEYBOARD])
AFTER = replace(BEFORE, captured_us=2_000_012)


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT, prefix=".wake-receipt-test-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)

    def cli(self, *args, success=True):
        # Only the per-test journal stub, if any, is on the child's search path.
        result = subprocess.run(
            [sys.executable, "-B", ROOT / "wake-receipt", *args], cwd=self.work,
            env={**os.environ, "PATH": str(self.work)}, text=True, capture_output=True, timeout=10,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            return result.stdout
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def test_dock_cycle(self):
        for side, count in [("before", 3), ("after", 2)]:
            output = self.cli("snapshot", "--sysfs", FIXTURE / side / "sys/bus/usb/devices")
            data = json.loads(output)
            self.assertEqual(len(data["devices"]), count)
            self.assertEqual(data["skipped"], 0)
            self.assertIsNone(data["boot_id"])
            self.assertNotIn("serial", output.lower())
            (self.work / side).write_text(output)

        report = self.cli("receipt", "before", "after", "--kernel-log", FIXTURE / "kernel.log")
        self.assertIn("2 returned, 1 missing, 0 present in both, 0 new.", report)
        self.assertIn("Suspend entry and exit found", report)
        self.assertIn("| Returned | USB Dock | `2109:2817` | `2` | `001:004` | `005:008`", report)
        self.assertIn("| Returned | USB Keyboard | `046d:c31c` | `2.3` | `001:005` | `005:010`", report)
        audio = next(line for line in report.splitlines() if "USB Audio Interface" in line)
        self.assertIn("| Missing | USB Audio Interface | `1235:8211` | `2.4` | `001:006` | Absent", audio)
        self.assertIn("`1-2.4` Disconnect #6", audio)
        self.assertIn("`5-2.4` Descriptor read failed (-71)", audio)
        self.assertIn("Address #11 rejected (-71)", audio)
        self.assertIn("Unable to enumerate", audio)
        self.assertNotIn("serial", report.lower())
        self.assertNotIn("5-7", report)
        self.assertIn("USB events without a unique match: 1.", report)
        self.assertNotIn("Reset #5", report)  # Before suspend entry.
        without_log = self.cli("receipt", "before", "after")
        self.assertIn("Journal lookup skipped", without_log)
        self.assertIn("2 returned, 1 missing", without_log)

    def test_journal_scope_and_unavailable_journal(self):
        (self.work / "before").write_text(wr.snapshot_json(BEFORE))
        (self.work / "after").write_text(wr.snapshot_json(AFTER))
        args = ("receipt", "before", "after")
        self.assertIn("Kernel journal unavailable", self.cli(*args))
        stub = self.work / "journalctl"
        stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > args\necho 'usb 1-2.3: USB disconnect, device number 5'\n")
        stub.chmod(0o700)
        self.assertIn("Journal lookup disabled", self.cli(*args, "--no-journal"))
        self.assertFalse((self.work / "args").exists())
        report = self.cli(*args)
        journal_args = (self.work / "args").read_text().splitlines()
        for flag in ["--dmesg", "--boot=" + BOOT.replace("-", ""), "--since=@1.000001",
                     "--until=@2.000012", "--output=cat"]:
            self.assertIn(flag, journal_args)
        self.assertIn("| Returned | USB Keyboard", report)
        self.assertIn("Disconnect #5", report)
        stub.write_text("#!/bin/sh\necho 'private details' >&2\nexit 1\n")
        report = self.cli(*args)
        self.assertIn("No readable kernel journal", report)
        self.assertIn("| Present in both | USB Keyboard", report)
        self.assertNotIn("private details", report)

    def test_invalid_pairs_and_malformed_input(self):
        (self.work / "before").write_text(wr.snapshot_json(BEFORE))
        for data, error in [
            ("{", "cannot read snapshot"),
            (wr.snapshot_json(replace(AFTER, captured_us=0)), "precedes"),
            (wr.snapshot_json(replace(AFTER, boot_id=BOOT.replace("1", "9"))), "different boots"),
            (wr.snapshot_json(replace(AFTER, devices=[KEYBOARD, KEYBOARD])), "duplicate USB port"),
        ]:
            with self.subTest(error=error):
                (self.work / "after").write_text(data)
                self.assertIn(error, self.cli("receipt", "before", "after", success=False))

    def test_incomplete_scan_warns_in_receipt(self):
        (self.work / "1-2.3").mkdir()
        incomplete = wr.capture(self.work)
        self.assertEqual(incomplete.skipped, 1)
        self.assertIn("0 before and 1 after", wr.receipt(BEFORE, incomplete, "", "No log."))


class ComparisonTests(unittest.TestCase):
    def test_same_address_needs_evidence_of_return(self):
        for message, status in [
            ("reset full-speed USB device number 5 using xhci_hcd", "Present in both"),
            ("USB disconnect, device number 9", "Present in both"),
            ("USB disconnect, device number 5", "Returned"),
            ("new full-speed USB device number 5 using xhci_hcd", "Returned"),
            ("new SuperSpeed Plus Gen 2x1 USB device number 5 using xhci_hcd", "Returned"),
        ]:
            with self.subTest(message=message):
                report = wr.receipt(BEFORE, AFTER, f"usb 1-2.3: {message}", "Log.")
                self.assertIn(f"| {status} | USB Keyboard", report)
                self.assertNotIn("Disconnect #9", report)

    def test_address_change_without_controller_metadata(self):
        before = replace(BEFORE, roots={})
        after = replace(AFTER, roots={}, devices=[replace(KEYBOARD, address=11)])
        report = wr.receipt(before, after, "", "No log.")
        self.assertIn("| Returned | USB Keyboard", report)
        self.assertIn("Some root hubs could not be matched", report)
        other_bus = replace(after, devices=[replace(KEYBOARD, bus=5)])
        report = wr.receipt(before, other_bus, "", "No log.")
        self.assertIn("0 returned, 1 missing, 0 present in both, 1 new.", report)

    def test_reused_bus_and_identical_models_on_different_ports(self):
        other = replace(KEYBOARD, address=7, port="2.4")
        before = replace(BEFORE, devices=[KEYBOARD, other])
        moved = replace(KEYBOARD, bus=5, address=7)
        after = replace(AFTER, devices=[KEYBOARD, moved], roots={1: "other:usb2", 5: "controller:usb2"})
        pairs, _ = wr.match_buses(before, after)
        self.assertEqual(pairs, {1: 5})
        rows = wr.compare(before, after, pairs)
        self.assertEqual([(r.before, r.after) for r in rows], [(KEYBOARD, moved), (other, None), (None, KEYBOARD)])
        events, _ = wr.parse_log("usb 1-2.3: USB disconnect, device number 5")
        self.assertEqual(wr.attach_events(rows, events, pairs), 1)

    def test_replacement_at_same_port_separates_models_and_ambiguous_errors(self):
        after = replace(AFTER, devices=[replace(KEYBOARD, product="abcd", name="Replacement")])
        log = "usb 1-2.3: New USB device found, idVendor=046d, idProduct=abcd\nusb 1-2-port3: unable to enumerate USB device"
        report = wr.receipt(BEFORE, after, log, "Log.")
        self.assertIn("| Missing | USB Keyboard", report)
        self.assertIn("| New | Replacement", report)
        self.assertEqual(report.count("Detected 046d:abcd"), 1)
        self.assertNotIn("Unable to enumerate", report)

    def test_multiple_cycles_do_not_supply_return_evidence(self):
        log = "PM: suspend entry (deep)\nusb 1-2.3: USB disconnect, device number 5\nPM: suspend exit\n" * 2
        report = wr.receipt(BEFORE, AFTER, log, "Log.")
        self.assertIn("USB events were omitted", report)
        self.assertIn("| Present in both | USB Keyboard", report)
        self.assertNotIn("Disconnect #5", report)

    def test_product_text_stays_in_one_markdown_cell(self):
        snapshot = replace(BEFORE, devices=[replace(KEYBOARD, name="Keys|[link](x)\n<b>`")])
        report = wr.receipt(snapshot, snapshot, "", "No log.")
        row = next(line for line in report.splitlines() if "Keys" in line)
        self.assertEqual(row.count("|"), 8)
        self.assertIn("Keys&#124;&#91;link&#93;(x) &#60;b&#62;&#96;", row)
