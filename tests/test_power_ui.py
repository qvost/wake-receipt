import fcntl
import importlib.util
import json
import os
from dataclasses import replace
from pathlib import Path
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import wake_receipt as wr

BYLINE = "Printed by qvost"


class PowerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "sys"
        self.usb = self.root / "bus/usb/devices"
        self.usb.mkdir(parents=True)

    def write(self, device, **values):
        path = self.root / "class" / device
        path.mkdir(parents=True, exist_ok=True)
        for key, value in values.items():
            (path / key).write_text(str(value))

    def test_capture_and_compare_power(self):
        self.write("power_supply/BAT0", type="Battery", energy_now=40_000_000, energy_full=50_000_000)
        self.write("power_supply/mouse", type="Battery", scope="Device", capacity=25)
        self.write("power_supply/AC", type="Mains", online=0)
        self.write("wakeup/wakeup0", name="XHC", event_count=48, wakeup_count=2)
        before = replace(wr.capture(self.usb), captured_us=0)
        self.write("power_supply/BAT0", energy_now=38_500_000)
        self.write("wakeup/wakeup0", event_count=51, wakeup_count=3)
        after = replace(wr.capture(self.usb), captured_us=7_200_000_000)
        self.assertEqual(wr.parse_snapshot(json.loads(wr.snapshot_json(after))), after)
        self.assertEqual(wr.measure(before, after), wr.Power(7200, 1500, 0.75, 3, False, "Moderate drain"))
        self.assertEqual(wr.wake_changes(before, after), {"wakeup0": wr.WakeCounter("XHC", 3, 1)})

    def test_charge_estimate_and_partial_packs(self):
        self.write("power_supply/BAT1", type="Battery", charge_now=2_000_000, charge_full=4_000_000,
                   voltage_min_design=12_000_000, voltage_now=13_000_000)
        before = wr.capture(self.usb)
        self.assertEqual(before.battery, wr.Battery(["BAT1"], 24_000_000, 50, True))
        self.write("power_supply/BAT1", charge_now=1_900_000, voltage_now=12_500_000)
        after = replace(wr.capture(self.usb), captured_us=before.captured_us + 3_600_000_000)
        self.assertEqual(wr.measure(before, after).watts, 1.2)
        self.assertIn("design voltage", wr.render(wr.analyze(before, after, "", "")).text())
        self.write("power_supply/BAT2", type="Battery", energy_now="unreadable", capacity=15)
        self.assertIsNone(wr.capture(self.usb).battery.energy_uwh)
        self.assertIsNone(wr.measure(before, wr.capture(self.usb)).watts)
        self.write("power_supply/BAT2", energy_now=10_000_000, energy_full=20_000_000)
        self.assertEqual(wr.capture(self.usb).battery.energy_uwh, 32_800_000)

    def test_capacity_only_and_no_battery(self):
        empty = wr.capture(self.usb)
        self.assertIsNone(empty.battery)
        self.assertEqual(empty.wakeup, {})
        self.write("power_supply/BAT0", type="Battery", capacity=60)
        start = replace(wr.capture(self.usb), captured_us=0)
        self.write("power_supply/BAT0", capacity=56)
        power = wr.measure(start, wr.capture(self.usb))
        self.assertIsNone(power.watts)
        self.assertEqual(power.percent_points, 4)
        self.assertEqual(power.verdict, "No energy readings")
        old = json.loads(wr.snapshot_json(empty))
        del old["battery"], old["wakeup"]
        self.assertEqual(wr.parse_snapshot(old), empty)
        for key, value in [("battery", {"packs": ["BAT0"], "percent": 101}),
                           ("battery", {"packs": ["BAT0"], "energy_uwh": True}),
                           ("wakeup", {"a": {"name": "LID", "wakeups": -1, "events": 1}})]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                wr.parse_snapshot({**old, key: value})

    def test_unreliable_intervals_do_not_get_severity_colors(self):
        report = wr.demo_history()[0]
        start, end = report.before, report.after
        for changed, verdict in [
            (replace(end, captured_us=start.captured_us), "Under one minute"),
            (replace(end, battery=replace(end.battery, charging=True)), "Charging detected"),
            (replace(end, battery=replace(end.battery, energy_uwh=49_000_000)), "Battery gained charge"),
            (replace(end, battery=None), "No battery readings"),
        ]:
            with self.subTest(verdict=verdict):
                r = wr.analyze(start, changed, "", "")
                self.assertEqual(r.power.verdict, verdict)
                self.assertEqual(wr.tone(r), "quiet")
                self.assertEqual(wr.sparkline([r]), "·")
        self.assertIsNone(wr.measure(start, start).watts)

    def test_rank_counter_deltas_and_ignore_resets(self):
        old = wr.WakeCounter("XHC", 20, 5)
        before = replace(wr.capture(self.usb), wakeup={str(i): old for i in range(5)})
        after = replace(before, wakeup={
            "0": wr.WakeCounter("XHC", 200, 6), "1": wr.WakeCounter("XHC", 23, 7),
            "2": wr.WakeCounter("XHC", 1, 1), "3": wr.WakeCounter("LID", 100, 9),
            "4": old, "5": wr.WakeCounter("XHC", 200, 14),
        })
        self.assertEqual(list(wr.wake_changes(before, after).items()), [
            ("1", wr.WakeCounter("XHC", 3, 2)), ("0", wr.WakeCounter("XHC", 180, 1)),
        ])

    def test_mode_needs_one_complete_cycle(self):
        sample = wr.demo_history()[0]
        for log, mode in [(sample.log, "s2idle"), (sample.log.replace("s2idle", "deep"), "deep"),
                          (sample.log + "\n" + sample.log, None), ("PM: suspend entry (deep)", None),
                          ("PM: suspend exit\nPM: suspend entry (deep)", None), ("", None)]:
            with self.subTest(mode=mode):
                self.assertEqual(wr.analyze(sample.before, sample.after, log, "").mode, mode)


class InspectorTests(unittest.TestCase):
    def setUp(self):
        self.reports = wr.demo_history()
        self.state = wr.Inspector()

    def key(self, key, colors=True):
        self.state.handle(key, len(self.reports), 12, colors)

    def test_receipt_widths_color_and_drain_scale(self):
        for width in (30, 34, 40, 48, 64, 68, 90):
            with self.subTest(width=width):
                paper = wr.render(self.reports[0], width, history=self.reports)
                output = paper.text()
                self.assertLessEqual(max(map(wr.cells, output.splitlines())), width)
                self.assertIn(BYLINE, output)
                self.assertIn(wr.PROJECT, output)
                self.assertIn("9,600 mWh", output)
                self.assertIn("High drain", output)
                self.assertNotIn("\x1b", output)
                self.assertIn("\x1b[1;31mHigh drain", paper.text(True))
        self.assertEqual(wr.meter(0.75, 2, 3, "warn")[0], ("█▏", "warn"))
        self.assertEqual(wr.meter(3, 2, 6, "bad")[0][0], "██████")
        self.assertEqual(wr.sparkline(self.reports), "▃▂▄█▂▄▂▇")

    def test_long_untrusted_labels_and_journal_controls(self):
        r = self.reports[0]
        r.rows[0].before = replace(r.rows[0].before, name="鍵盤" * 40 + "\033[2J\r\nword")
        r.log = "PM: suspend exit\n\033]0;unsafe\a\n" + "字" * 110
        for view in ("receipt", "details", "journal"):
            self.state.view = view
            output = self.state.content(self.reports, 34).text()
            self.assertNotIn("\033", output)
            self.assertNotIn("\a", output)
            self.assertLessEqual(max(map(wr.cells, output.splitlines())), 34)

    def test_select_pin_compare_and_scroll(self):
        self.key("KEY_LEFT")
        self.assertEqual(self.state.index, 0)
        self.key(" ")
        self.key("KEY_RIGHT")
        self.key("c")
        self.assertEqual((self.state.pinned, self.state.index), (0, 1))
        self.assertIn("-1.00 W", self.state.content(self.reports, 42).text())
        self.key("u")
        self.assertIn("-1,000 mW", self.state.content(self.reports, 42).text())
        self.key("t", colors=False)
        self.assertEqual(self.state.theme, 0)
        self.key("t")
        self.assertEqual(self.state.theme, 1)
        self.key("KEY_END")
        self.key("l")
        self.assertEqual(self.state.index, len(self.reports) - 1)
        self.key("KEY_HOME")
        self.key(" ")
        self.assertIsNone(self.state.pinned)
        self.key("d")
        self.assertIn("Unable to enumerate", self.state.content(self.reports, 60).text())
        self.key("KEY_NPAGE")
        self.assertEqual(self.state.scroll, 12)
        self.key("j")
        self.assertEqual(self.state.scroll, 0)
        self.assertIn("PM: suspend entry", self.state.content(self.reports, 60).text())
        self.key("\x1b")
        self.assertEqual(self.state.view, "receipt")
        self.key("c")
        self.assertIn("second receipt", self.state.content(self.reports[:1], 34).text())

    def test_saved_journal_is_lazy_and_scoped(self):
        report = self.reports[0]
        report.source, report.archived = wr.JOURNAL, True
        with patch.object(wr, "read_kernel_log", return_value=("Full journal", wr.JOURNAL)) as lookup:
            self.state.content(self.reports, 64)
            lookup.assert_not_called()
            self.key("j")
            self.assertIn("Full journal", self.state.content(self.reports, 64).text())
            self.state.content(self.reports, 64)
            lookup.assert_called_once_with(report.before, report.after, None, False)


class OutputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.env = dict(os.environ, XDG_STATE_HOME=tmp.name, TERM="xterm-256color", PYTHONUTF8="1")
        self.env.pop("NO_COLOR", None)
        self.env.pop("FORCE_COLOR", None)
        self.command = [sys.executable, "-B", ROOT / "wake-receipt"]

    def pipe(self, *args, success=True):
        process = subprocess.run([*self.command, *args], cwd=self.work, env=self.env,
                                 capture_output=True, text=True, timeout=10)
        self.assertEqual(process.returncode == 0, success, process.stderr)
        self.assertNotIn("Traceback", process.stderr)
        self.assertNotIn("\x1b", process.stdout)
        if success:
            self.assertEqual(process.stderr, "")
            return process.stdout
        self.assertEqual(process.stdout, "")
        return process.stderr

    def test_script_modes_and_help(self):
        for args in [("--demo",), ("--demo", "--plain"), ("history", "--demo", "--plain"),
                     ("--demo", "--json"), ("--json", "history", "--demo")]:
            with self.subTest(args=args):
                text = self.pipe(*args)
                self.assertNotIn(wr.AUTHOR, text)
                self.assertNotIn(wr.PROJECT, text)
                self.assertTrue(text.isascii())
                if "--json" in args:
                    data = json.loads(text)
                    if "history" in args:
                        self.assertEqual(len(data), 8)
                        data = data[0]
                    self.assertEqual(data["power"]["watts"], 1.2)
                    self.assertEqual(data["sleep_mode"], "s2idle")
                    self.assertEqual(data["wake_sources"]["wakeup0"]["wakeups"], 6)
                    self.assertNotIn("log", data)
                elif "--plain" in args:
                    self.assertIn("1.20 W", text)
                    self.assertNotIn("|", text)
                else:
                    self.assertTrue(text.startswith("# USB wake receipt"))
        self.assertIn("needs a terminal", self.pipe("--demo", "-i", success=False))
        self.assertIn("one output format", self.pipe("--plain", "history", "--json", success=False))
        self.assertIn(BYLINE, self.pipe("--help"))
        self.assertIn(wr.PROJECT, self.pipe("receipt", "--help"))
        self.assertNotIn(wr.AUTHOR, self.pipe("--plain", "--help"))

    def test_history_is_opt_in_private_and_deduplicated(self):
        self.assertEqual(json.loads(self.pipe("history", "--json")), [])
        self.assertIsNone(json.loads(self.pipe("--json")))
        directory = self.work / "wake-receipt"
        args = ("receipt", "first", "last", "--kernel-log", "kernel", "--json")
        for sample in reversed(wr.demo_history()[:2]):
            (self.work / "first").write_text(wr.snapshot_json(sample.before))
            (self.work / "last").write_text(wr.snapshot_json(sample.after))
            (self.work / "kernel").write_text(sample.log + "\nusb 1-2.3: SerialNumber: private-string\n")
            direct = self.pipe(*args)
            self.assertFalse((directory / f"{sample.key}.json").exists())
            for _ in range(2):
                self.assertEqual(self.pipe(*args, "--save"), direct)
        records = list(directory.iterdir())
        self.assertEqual(len(records), 2)
        for path in records:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("private-string", path.read_text())
        data = json.loads(self.pipe("history", "--json"))
        self.assertEqual([r["power"]["watts"] for r in data], [1.2, 0.2])
        self.assertEqual(json.loads(self.pipe("--json")), json.loads(direct))
        self.assertIn("USB Audio Interface", self.pipe("--plain"))
        self.assertIn("1.20 W", self.pipe("--history-dir", directory, "history"))

    def test_recent_receipts_skip_broken_records_and_respect_the_selected_time(self):
        samples = wr.demo_history()
        for report in samples:
            wr.save_report(report, self.work)
        (self.work / "9999999999999999-0.json").write_text("{")
        with patch.object(sys, "stderr") as errors:
            self.assertEqual(wr.load_history(self.work, limit=1)[0].key, samples[0].key)
            self.assertTrue(errors.write.called)
        selected = wr.load_history(self.work, limit=2, until=samples[2].after.captured_us)
        self.assertEqual([r.key for r in selected], [samples[2].key, samples[3].key])

    def terminal(self, *args, keys=b""):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        old = termios.tcgetattr(slave)
        output = bytearray()
        with subprocess.Popen([*self.command, *args], cwd=self.work, env=self.env,
                              stdin=slave, stdout=slave, stderr=slave) as process:
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if select.select([master], [], [], 0.1)[0]:
                        output.extend(os.read(master, 8192))
                        if keys and BYLINE.encode() in output:
                            os.write(master, keys)
                            keys = b""
                    elif process.poll() is not None:
                        break
                self.assertEqual(process.poll(), 0, output[-500:])
            finally:
                if process.poll() is None:
                    process.kill()
        self.assertEqual(termios.tcgetattr(slave), old)
        return output.decode()

    def test_color_is_terminal_only_and_no_color_wins(self):
        colored = self.terminal("--demo")
        self.assertIn("\x1b[1;31mHigh drain", colored)
        self.assertIn(BYLINE, colored)
        self.env["NO_COLOR"] = "1"
        mono = self.terminal("--demo")
        self.assertNotIn("\x1b", mono)
        self.assertIn("█", mono)
        self.assertIn(wr.PROJECT, mono)
        self.assertNotIn(wr.AUTHOR, self.terminal("--demo", "--plain"))
        self.assertEqual(json.loads(self.terminal("--demo", "--json"))["sleep_mode"], "s2idle")

    @unittest.skipUnless(importlib.util.find_spec("curses"), "Python lacks curses")
    def test_live_inspector_restores_terminal_and_exports_without_overwrite(self):
        output = self.terminal("-i", "--demo", keys=b" clutdj\x1bre eq")
        self.assertIn("Reference", output)
        self.assertIn("Milliwatts", output)
        self.assertIn("Amber ink", output)
        self.assertIn("PM: suspend entry", output)
        snippets = list(self.work.glob("wake-*.txt"))
        self.assertEqual(len(snippets), 2)
        for snippet in snippets:
            text = snippet.read_text()
            self.assertIn("200 mW", text)
            self.assertNotIn("PM: suspend", text)
            self.assertNotIn("\x1b", text)
            self.assertEqual(snippet.stat().st_mode & 0o777, 0o600)
