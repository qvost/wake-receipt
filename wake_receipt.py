#!/usr/bin/env python3
"""Check battery drain and USB devices after suspend."""

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unicodedata

SYSFS = Path("/sys/bus/usb/devices")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
NUMBER = r"[1-9][0-9]*"
PORT = rf"{NUMBER}(?:\.{NUMBER})*"
NODE = re.compile(rf"({NUMBER})-({PORT})")
USB_ID = re.compile(r"[0-9a-fA-F]{4}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
AUTHOR = "Siddid Pandey"
PROJECT = "github.com/qvost/wake-receipt"
JOURNAL = "Kernel journal filtered to the shared boot and capture window."


@dataclass(frozen=True)
class Device:
    bus: int
    address: int
    port: str
    vendor: str
    product: str
    name: str

    @property
    def node(self) -> str:
        return f"{self.bus}-{self.port}"

    @property
    def model(self) -> tuple[str, str]:
        return self.vendor, self.product


@dataclass(frozen=True)
class Battery:
    packs: list[str]
    energy_uwh: int | None
    percent: float | None
    estimated: bool = False
    charging: bool = False


@dataclass(frozen=True)
class WakeCounter:
    name: str
    events: int
    wakeups: int


@dataclass(frozen=True)
class Snapshot:
    captured_us: int
    boot_id: str | None
    roots: dict[int, str]
    devices: list[Device]
    skipped: int = 0
    battery: Battery | None = None
    wakeup: dict[str, WakeCounter] = field(default_factory=dict)


def optional_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def entries(directory: Path) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except OSError:
        return []


def reading(path: Path) -> int | None:
    value = optional_text(path)
    if value.isdecimal() and len(value) < 19:
        return int(value)
    return None


def read_battery(directory: Path) -> Battery | None:
    packs = [p for p in entries(directory) if optional_text(p / "type") == "Battery"
             and optional_text(p / "scope") != "Device" and optional_text(p / "present") != "0"]
    if not packs:
        return None
    energy, full = [], []
    estimated = False
    for pack in packs:
        now = reading(pack / "energy_now")
        maximum = reading(pack / "energy_full")
        if now is None:
            # Use the same nominal voltage at both ends. Live voltage changes under load.
            charge = reading(pack / "charge_now")
            voltage = reading(pack / "voltage_min_design")
            if charge is not None and voltage:
                estimated = True
                now = round(charge * voltage / 1_000_000)
                maximum = round((reading(pack / "charge_full") or 0) * voltage / 1_000_000)
        if now is not None:
            energy.append(now)
        if maximum:
            full.append(maximum)
    total = sum(energy) if len(energy) == len(packs) else None
    percent = reading(packs[0] / "capacity") if len(packs) == 1 else None
    if percent is None and total is not None and len(full) == len(packs):
        percent = min(100, 100 * total / sum(full))
    charging = any(optional_text(p / "status") == "Charging" for p in packs)
    return Battery([p.name for p in packs], total, percent if percent is not None and percent <= 100 else None,
                   estimated, charging)


def read_wakeup(directory: Path) -> dict[str, WakeCounter]:
    counters = {}
    for source in entries(directory):
        name = optional_text(source / "name")
        events = reading(source / "event_count")
        wakeups = reading(source / "wakeup_count")
        if name and events is not None and wakeups is not None:
            counters[source.name] = WakeCounter(name, events, wakeups)
    return counters


def read_root(source: Path, entry: Path) -> str | None:
    # Each controller can expose separate root hubs for USB 2 and USB 3.
    if not entry.is_symlink() or len(source.parents) < 3:
        return None
    try:
        target = entry.resolve(strict=True)
        controller = target.parent.relative_to(source.parents[2] / "devices")
    except (OSError, RuntimeError, ValueError):
        return None
    protocol = re.fullmatch(r"([0-9]+)\.[0-9]+", optional_text(entry / "version"))
    if target.name != entry.name or not controller.parts or protocol is None:
        return None
    return f"{controller}:usb{protocol[1]}"


def capture(source: Path) -> Snapshot:
    source = source.resolve(strict=True)
    live = source == SYSFS
    # A single scan may race with hotplug. Record any device we couldn't read.
    devices, roots, skipped = [], {}, 0
    for entry in sorted(source.iterdir()):
        hub = re.fullmatch(rf"usb({NUMBER})", entry.name)
        if hub:
            root = read_root(source, entry)
            if root is not None:
                roots[int(hub[1])] = root
            continue
        node = NODE.fullmatch(entry.name)
        if not node:
            continue
        try:
            bus = int((entry / "busnum").read_text(encoding="ascii"))
            address = int((entry / "devnum").read_text(encoding="ascii"))
            vendor, product = (
                (entry / attr).read_text(encoding="ascii").strip().lower()
                for attr in ("idVendor", "idProduct")
            )
            if (bus != int(node[1]) or not 1 <= address <= 127
                    or not USB_ID.fullmatch(vendor) or not USB_ID.fullmatch(product)):
                raise ValueError("invalid USB attributes")
        except (OSError, ValueError):
            skipped += 1
            continue
        devices.append(Device(bus, address, node[2], vendor, product, optional_text(entry / "product")))
    boot_id = optional_text(BOOT_ID) if live else ""
    battery, wakeup = None, {}
    if source.parts[-3:] == ("bus", "usb", "devices"):
        # A fixture tree must never pick up the host's battery or wake counters.
        classes = source.parents[2] / "class"
        battery = read_battery(classes / "power_supply")
        wakeup = read_wakeup(classes / "wakeup")
    return Snapshot(time.time_ns() // 1_000, boot_id if UUID.fullmatch(boot_id) else None,
                    roots, devices, skipped, battery, wakeup)


def snapshot_json(snapshot: Snapshot) -> str:
    return json.dumps({"version": 1, **asdict(snapshot)}, indent=2)


def natural(value: object, minimum: int = 1) -> bool:
    return type(value) is int and value >= minimum


def parse_power(data: dict) -> tuple[Battery | None, dict[str, WakeCounter]]:
    battery = None
    raw = data.get("battery")
    if raw is not None:
        if not isinstance(raw, dict):
            raise ValueError("invalid battery")
        packs, energy, percent = raw.get("packs"), raw.get("energy_uwh"), raw.get("percent")
        estimated, charging = raw.get("estimated", False), raw.get("charging", False)
        if (not isinstance(packs, list) or not packs or not all(isinstance(p, str) and p for p in packs)
                or (energy is not None and not (natural(energy, 0) and energy < 10**18))
                or (percent is not None and not (type(percent) in (int, float) and 0 <= percent <= 100))
                or type(estimated) is not bool or type(charging) is not bool):
            raise ValueError("invalid battery reading")
        battery = Battery(packs, energy, percent, estimated, charging)
    counters = data.get("wakeup", {})
    if not isinstance(counters, dict):
        raise ValueError("invalid wake counters")
    wakeup = {}
    for key, counter in counters.items():
        if (not isinstance(counter, dict) or not isinstance(counter.get("name"), str)
                or not natural(counter.get("events"), 0) or not natural(counter.get("wakeups"), 0)):
            raise ValueError("invalid wake counter")
        wakeup[key] = WakeCounter(counter["name"], counter["events"], counter["wakeups"])
    return battery, wakeup


def read_snapshot(path: Path) -> Snapshot:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return parse_snapshot(data)
    except (OSError, ValueError, OverflowError) as exc:
        raise ValueError(f"cannot read snapshot {path}: {exc}") from None


def parse_snapshot(data: object) -> Snapshot:
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("expected snapshot format version 1")
    captured_us = data.get("captured_us")
    boot_id = data.get("boot_id")
    roots = data.get("roots")
    devices = data.get("devices")
    skipped = data.get("skipped", 0)
    if not natural(captured_us, 0) or not natural(skipped, 0):
        raise ValueError("invalid capture time or skipped-device count")
    EPOCH + timedelta(microseconds=captured_us)
    if boot_id is not None and (not isinstance(boot_id, str) or not UUID.fullmatch(boot_id)):
        raise ValueError("invalid boot ID")
    if not isinstance(roots, dict) or any(
        not re.fullmatch(NUMBER, bus) or not isinstance(root, str) or not root
        for bus, root in roots.items()
    ):
        raise ValueError("invalid root hubs")
    if not isinstance(devices, list):
        raise ValueError("invalid device list")
    parsed, seen = [], set()
    for entry in devices:
        if not isinstance(entry, dict):
            raise ValueError("invalid device entry")
        bus, address, port, vendor, product, name = (
            entry.get(key) for key in ("bus", "address", "port", "vendor", "product", "name")
        )
        if not natural(bus) or not natural(address) or address > 127:
            raise ValueError("invalid USB bus or address")
        if not all(isinstance(v, str) for v in (port, vendor, product, name)):
            raise ValueError("invalid USB device fields")
        if not re.fullmatch(PORT, port) or not USB_ID.fullmatch(vendor) or not USB_ID.fullmatch(product):
            raise ValueError("invalid USB port or model")
        if (bus, port) in seen:
            raise ValueError("duplicate USB port")
        seen.add((bus, port))
        parsed.append(Device(bus, address, port, vendor.lower(), product.lower(), name))
    battery, wakeup = parse_power(data)
    return Snapshot(captured_us, boot_id, {int(bus): root for bus, root in roots.items()},
                    parsed, skipped, battery, wakeup)


@dataclass(frozen=True)
class Event:
    node: str
    kind: str
    label: str
    address: int | None = None
    model: tuple[str, str] | None = None


@dataclass
class Comparison:
    before: Device | None
    after: Device | None
    events: list[Event]

    @property
    def status(self) -> str:
        if self.before is None:
            return "New"
        if self.after is None:
            return "Missing"
        if (self.before.bus, self.before.address) != (self.after.bus, self.after.address):
            return "Returned"
        if any(e.kind in {"disconnect", "new"} and e.node == self.after.node
               and e.address == self.after.address for e in self.events):
            return "Returned"
        return "Present in both"


def match_buses(before: Snapshot, after: Snapshot) -> tuple[dict[int, int], bool]:
    def unique_roots(snapshot: Snapshot) -> dict[str, int]:
        counts = Counter(snapshot.roots.values())
        return {root: bus for bus, root in snapshot.roots.items() if counts[root] == 1}

    left, right = unique_roots(before), unique_roots(after)
    pairs = {bus: right[root] for root, bus in left.items() if root in right}
    paired_after = set(pairs.values())
    before_buses = {device.bus for device in before.devices}
    after_buses = {device.bus for device in after.devices}
    unmatched_before = before_buses - pairs.keys()
    unmatched_after = after_buses - paired_after

    # A bus number can be reused by a different controller after resume.
    for bus in unmatched_before & unmatched_after:
        before_root, after_root = before.roots.get(bus), after.roots.get(bus)
        if before_root is None or after_root is None or before_root == after_root:
            pairs[bus] = bus
    return pairs, bool(unmatched_before or unmatched_after)


def compare(before: Snapshot, after: Snapshot, bus_pairs: dict[int, int]) -> list[Comparison]:
    remaining = {(device.bus, device.port, device.model): device for device in after.devices}
    rows = []
    for device in before.devices:
        bus = bus_pairs.get(device.bus)
        match = remaining.pop((bus, device.port, device.model), None) if bus is not None else None
        rows.append(Comparison(device, match, []))
    rows.extend(Comparison(None, device, []) for device in remaining.values())
    return rows


def event_from_line(line: str) -> Event | None:
    match = re.fullmatch(rf"usb ({NUMBER}-{PORT}): (.+)", line)
    if not match:
        failure = re.fullmatch(
            rf"usb (?:usb({NUMBER})|({NUMBER}-{PORT}))-port({NUMBER}): unable to enumerate USB device",
            line,
        )
        if failure:
            bus, hub, port = failure.groups()
            node = f"{bus}-{port}" if bus else f"{hub}.{port}"
            return Event(node, "error", "Unable to enumerate")
        return None
    node, message = match.groups()
    disconnect = re.fullmatch(rf"USB disconnect, device number ({NUMBER})", message)
    if disconnect:
        return Event(node, "disconnect", f"Disconnect #{disconnect[1]}", int(disconnect[1]))
    enumeration = re.fullmatch(
        rf"(new|reset) (?:[\w-]+ )+USB device number ({NUMBER})(?: using [\w-]+)?", message
    )
    if enumeration:
        kind, address = enumeration.groups()
        label = "Enumeration started" if kind == "new" else "Reset"
        return Event(node, kind, f"{label} #{address}", int(address))
    found = re.fullmatch(
        rf"New USB device found, idVendor=({USB_ID.pattern}), idProduct=({USB_ID.pattern})(?:, .*)?",
        message,
    )
    if found:
        vendor, product = found[1].lower(), found[2].lower()
        return Event(node, "found", f"Detected {vendor}:{product}", model=(vendor, product))
    descriptor = re.fullmatch(r"device descriptor read/\d+, error (-?\d+)", message)
    if descriptor:
        return Event(node, "error", f"Descriptor read failed ({descriptor[1]})")
    rejected = re.fullmatch(rf"device not accepting address ({NUMBER}), error (-?\d+)", message)
    if rejected:
        return Event(node, "error", f"Address #{rejected[1]} rejected ({rejected[2]})", int(rejected[1]))
    return None


def log_lines(log: str) -> list[str]:
    return [re.sub(r"^(?:<\d+>)?\s*(?:\[\s*\d+\.\d+\]\s*)?", "", line).strip()
            for line in log.splitlines()]


def scan_log(log: str) -> tuple[list[Event], str, str | None]:
    lines = log_lines(log)
    entries = [i for i, line in enumerate(lines) if line.startswith("PM: suspend entry")]
    exits = [i for i, line in enumerate(lines) if line == "PM: suspend exit"]
    if len(entries) > 1 or len(exits) > 1 or (entries and exits and exits[0] < entries[0]):
        return [], "Suspend markers do not identify a single cycle. USB events were omitted.", None
    mode = None
    if entries and exits:
        note = "Suspend entry and exit found."
        entry = re.fullmatch(r"PM: suspend entry \((deep|s2idle|shallow)\)", lines[entries[0]])
        if entry:
            mode = entry[1]
    elif entries or exits:
        note = "Only one suspend marker found."
    else:
        note = "No suspend entry or exit marker found."
    start = entries[0] if entries else 0
    events = [event for line in lines[start:] if (event := event_from_line(line)) is not None]
    return events, note, mode


def parse_log(log: str) -> tuple[list[Event], str]:
    events, note, _ = scan_log(log)
    return events, note


def attach_events(rows: list[Comparison], events: list[Event], bus_pairs: dict[int, int]) -> int:
    endpoints: dict[str, list[tuple[int, Device]]] = defaultdict(list)
    error_ports: dict[str, set[int]] = defaultdict(set)
    reverse_pairs = {after: before for before, after in bus_pairs.items()}
    for index, row in enumerate(rows):
        for device, other_buses in ((row.before, bus_pairs), (row.after, reverse_pairs)):
            if device is not None:
                endpoints[device.node].append((index, device))
                error_ports[device.node].add(index)
                # Enumeration can fail at a renumbered port without assigning a device address.
                other_bus = other_buses.get(device.bus)
                if other_bus is not None:
                    error_ports[f"{other_bus}-{device.port}"].add(index)
    unattributed = 0
    for event in events:
        if event.kind == "error":
            matches = error_ports[event.node]
        else:
            matches = {
                index for index, device in endpoints[event.node]
                if (event.address is None or event.address == device.address)
                and (event.model is None or event.model == device.model)
            }
        if len(matches) == 1:
            rows[next(iter(matches))].events.append(event)
        else:
            unattributed += 1
    return unattributed


def journal_time(microseconds: int) -> str:
    seconds, fraction = divmod(microseconds, 1_000_000)
    return f"@{seconds}.{fraction:06d}"


def read_kernel_log(before: Snapshot, after: Snapshot, path: Path | None, no_journal: bool) -> tuple[str, str]:
    if path is not None:
        return path.read_text(encoding="utf-8", errors="replace"), "Supplied kernel log."
    if no_journal or before.boot_id is None or before.boot_id != after.boot_id:
        note = "Journal lookup disabled." if no_journal else "Journal lookup skipped without a shared boot ID."
        return "", note
    command = [
        "journalctl", "--dmesg", f"--boot={before.boot_id.replace('-', '')}",
        f"--since={journal_time(before.captured_us)}", f"--until={journal_time(after.captured_us)}",
        "--output=cat", "--no-pager", "--quiet",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return "", "Kernel journal unavailable."
    if result.returncode != 0 or not result.stdout.strip():
        return "", "No readable kernel journal entries for the capture window."
    return result.stdout, JOURNAL


def markdown_cell(value: str) -> str:
    special = set("&<>|\\`*_{}[]~")
    return "".join(
        " " if unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        else f"&#{ord(c)};" if c in special else c
        for c in value
    ).strip()


def capture_time(snapshot: Snapshot) -> str:
    return (EPOCH + timedelta(microseconds=snapshot.captured_us)).isoformat(timespec="microseconds").replace("+00:00", "Z")


def address_cell(device: Device | None) -> str:
    return f"`{device.bus:03d}:{device.address:03d}`" if device else "Absent"


@dataclass(frozen=True)
class Power:
    duration_s: float
    energy_mwh: float | None
    watts: float | None
    percent_points: float | None
    estimated: bool
    verdict: str

    @property
    def rated(self) -> bool:
        return self.verdict in ("Low drain", "Moderate drain", "High drain")


def measure(before: Snapshot, after: Snapshot) -> Power:
    seconds = (after.captured_us - before.captured_us) / 1_000_000
    start, end = before.battery, after.battery
    if start is None or end is None or start.packs != end.packs:
        reason = "Battery changed" if start and end else "No battery readings"
        return Power(seconds, None, None, None, False, reason)
    energy = watts = points = None
    if start.percent is not None and end.percent is not None:
        points = round(start.percent - end.percent, 3)
    if (start.energy_uwh is not None and end.energy_uwh is not None
            and start.estimated == end.estimated):
        energy = (start.energy_uwh - end.energy_uwh) / 1000
        if seconds:
            watts = energy * 3.6 / seconds
    if start.charging or end.charging:
        verdict = "Charging detected"
    elif (energy is not None and energy < 0) or (energy is None and points is not None and points < 0):
        verdict = "Battery gained charge"
    elif seconds < 60:
        verdict = "Under one minute"
    elif watts is None:
        verdict = "No energy readings"
    else:
        verdict = "Low drain" if watts < 0.5 else "Moderate drain" if watts < 1 else "High drain"
    return Power(seconds, energy, watts, points, start.estimated or end.estimated, verdict)


def wake_changes(before: Snapshot, after: Snapshot) -> dict[str, WakeCounter]:
    changes = {}
    for key, end in after.wakeup.items():
        start = before.wakeup.get(key)
        if not start or start.name != end.name:
            continue
        events = end.events - start.events
        wakeups = end.wakeups - start.wakeups
        if events >= 0 and wakeups >= 0 and (events or wakeups):
            changes[key] = WakeCounter(end.name, events, wakeups)
    return dict(sorted(changes.items(), key=lambda pair: (-pair[1].wakeups, -pair[1].events, pair[0])))


@dataclass
class Report:
    before: Snapshot
    after: Snapshot
    power: Power
    mode: str | None
    sources: dict[str, WakeCounter]
    rows: list[Comparison]
    source: str
    marker: str
    notes: list[str]
    log: str
    archived: bool = False
    demo: bool = False

    @property
    def key(self) -> str:
        return f"{self.after.captured_us}-{self.before.captured_us}"

    @property
    def counts(self) -> Counter:
        return Counter(row.status for row in self.rows)

    def to_dict(self) -> dict:
        return {
            "before": capture_time(self.before), "after": capture_time(self.after),
            "battery_before": asdict(self.before.battery) if self.before.battery else None,
            "battery_after": asdict(self.after.battery) if self.after.battery else None,
            "power": asdict(self.power), "sleep_mode": self.mode,
            "wake_sources": {k: asdict(v) for k, v in self.sources.items()},
            "usb": [{"status": r.status, **asdict(r)} for r in self.rows],
            "source": self.source, "markers": self.marker, "notes": self.notes, "demo": self.demo,
        }


def check_pair(before: Snapshot, after: Snapshot) -> None:
    if before.boot_id and after.boot_id and before.boot_id != after.boot_id:
        raise ValueError("snapshots are from different boots")
    if after.captured_us < before.captured_us:
        raise ValueError("after capture precedes before capture")


def analyze(before: Snapshot, after: Snapshot, log: str, source_note: str) -> Report:
    check_pair(before, after)
    bus_pairs, unmatched_roots = match_buses(before, after)
    rows = compare(before, after, bus_pairs)
    events, marker_note, mode = scan_log(log) if log else ([], "", None)
    unattributed = attach_events(rows, events, bus_pairs)
    notes = []
    if before.skipped or after.skipped:
        notes.append(f"Unreadable USB entries skipped: {before.skipped} before and {after.skipped} after. Missing counts may be inaccurate.")
    if unmatched_roots:
        notes.append("Some root hubs could not be matched. A bus number change can make a device appear missing or new.")
    if unattributed:
        notes.append(f"USB events without a unique match: {unattributed}.")
    order = {"Missing": 0, "Returned": 1, "Present in both": 2, "New": 3}
    rows.sort(key=lambda row: order[row.status])
    return Report(before, after, measure(before, after), mode, wake_changes(before, after),
                  rows, source_note, marker_note, notes, log)


def history_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(base) / "wake-receipt"


def evidence_log(log: str) -> str:
    """Retain only the lines needed to replay a comparison. Drop arbitrary journal text."""
    kept = []
    for line in log_lines(log):
        if line.startswith("PM: suspend entry"):
            known = re.fullmatch(r"PM: suspend entry \((deep|s2idle|shallow)\)", line)
            kept.append(line if known else "PM: suspend entry")
        elif line == "PM: suspend exit":
            kept.append(line)
        elif event := event_from_line(line):
            if event.model:
                line = f"usb {event.node}: New USB device found, idVendor={event.model[0]}, idProduct={event.model[1]}"
            kept.append(line)
    return "\n".join(kept)


def save_report(report: Report, directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {"before": {"version": 1, **asdict(report.before)},
              "after": {"version": 1, **asdict(report.after)},
              "log": evidence_log(report.log), "source": report.source}
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(record, handle)
            handle.flush()
            temp.replace(directory / f"{report.key}.json")
        finally:
            temp.unlink(missing_ok=True)


def load_history(directory: Path, limit: int | None = None, until: int | None = None) -> list[Report]:
    reports = []
    if not directory.exists():
        return reports
    paths = [p for p in directory.iterdir() if re.fullmatch(r"[0-9]+-[0-9]+\.json", p.name)]
    for path in sorted(paths, key=lambda p: int(p.name.split("-")[0]), reverse=True):
        if until is not None and int(path.name.split("-")[0]) > until:
            continue
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or not isinstance(data.get("log"), str)
                    or not isinstance(data.get("source"), str)):
                raise ValueError("invalid receipt")
            report = analyze(parse_snapshot(data.get("before")), parse_snapshot(data.get("after")),
                             data["log"], data["source"])
            if report.key != path.stem:
                raise ValueError("capture times do not match filename")
            report.archived = True
            reports.append(report)
            if len(reports) == limit:
                break
        except (ValueError, OSError, OverflowError) as exc:
            print(f"Skipping {path.name}: {exc}", file=sys.stderr)
    return reports


def demo_history() -> list[Report]:
    """Synthetic captures for trying the inspector without suspending a machine."""
    dock = Device(1, 4, "2", "2109", "2817", "USB Dock")
    audio = Device(1, 6, "2.4", "1235", "8211", "USB Audio Interface")
    keyboard = Device(1, 5, "2.3", "046d", "c31c", "USB Keyboard")
    reports = []
    for day, (hours, loss) in enumerate([(8, 9600), (7, 1400), (6, 4200), (8, 2240),
                                         (5, 7500), (7, 4900), (6, 960), (8, 3040)]):
        end = datetime(2026, 12, 28, 7, 30, tzinfo=timezone.utc) - timedelta(days=day)
        start_us = int((end - timedelta(hours=hours)).timestamp()) * 1_000_000
        events = [WakeCounter("XHC", 34, 8), WakeCounter("LID0", 16, 4), WakeCounter("rtc0", 3, 1)]
        changes = [WakeCounter("XHC", 34 + loss // 600, 8 + loss // 1600),
                   WakeCounter("LID0", 18, 5), WakeCounter("rtc0", 4, 1)]
        roots = {1: "pci0000:00/0000:00:14.0:usb2"}
        before = Snapshot(start_us, None, roots, [dock, keyboard, audio],
                          battery=Battery(["BAT0"], 42_000_000, 84),
                          wakeup={f"wakeup{i}": v for i, v in enumerate(events)})
        mode = "s2idle" if loss > 3500 else "deep"
        devices = [dock, keyboard]
        log = f"PM: suspend entry ({mode})\n"
        if day == 0:
            log += ("usb 1-2.4: USB disconnect, device number 6\n"
                    "usb 1-2.3: USB disconnect, device number 5\nPM: suspend exit\n"
                    "usb 1-2.3: new full-speed USB device number 5 using xhci_hcd\n"
                    "usb 1-2.4: device descriptor read/64, error -71\n"
                    "usb 1-2-port4: unable to enumerate USB device")
        else:
            devices.append(audio)
            log += "PM: suspend exit"
        after = Snapshot(int(end.timestamp()) * 1_000_000, None, roots, devices,
                         battery=Battery(["BAT0"], 42_000_000 - loss * 1000, 84 - loss / 500),
                         wakeup={f"wakeup{i}": v for i, v in enumerate(changes)})
        report = analyze(before, after, log, "Demo kernel log.")
        report.demo = True
        reports.append(report)
    return reports


def receipt(before: Snapshot, after: Snapshot, log: str, source_note: str) -> str:
    return markdown(analyze(before, after, log, source_note))


def markdown(report: Report) -> str:
    before, after, rows = report.before, report.after, report.rows
    counts = report.counts
    lines = [
        "# USB wake receipt", "",
        f"- Before capture: {capture_time(before)}",
        f"- After capture: {capture_time(after)}",
        f"- Kernel evidence: {markdown_cell(report.source)} {report.marker}".rstrip(),
        "",
        f"{counts['Returned']} returned, {counts['Missing']} missing, "
        f"{counts['Present in both']} present in both, {counts['New']} new.",
        "",
    ]
    if rows:
        lines.extend([
            "| Status | Device | USB ID | Port path | Before bus:address | After bus:address | Kernel evidence |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ])
        for row in rows:
            device = row.after or row.before
            assert device is not None
            name = device.name or (row.before.name if row.before else "")
            evidence = "<br>".join(dict.fromkeys(f"`{e.node}` {e.label}" for e in row.events)) or "None matched"
            lines.append(
                f"| {row.status} | {markdown_cell(name) or 'Unknown device'} | `{device.vendor}:{device.product}` "
                f"| `{device.port}` | {address_cell(row.before)} | {address_cell(row.after)} | {evidence} |"
            )
    else:
        lines.append("No USB devices were captured.")
    if report.notes:
        lines.extend(["", *(f"- {note}" for note in report.notes)])
    if report.mode or before.battery or after.battery or report.sources:
        lines.extend(["", "## Power", "", f"- Capture window: {duration(report.power)}",
                      f"- Suspend mode: {report.mode or 'unknown'}"])
        if before.battery or after.battery:
            power = Paper(64, False)
            print_power(power, report, False)
            lines.extend(["", *("    " + line for line in power.text().splitlines())])
        if report.sources:
            lines.extend(["", "| Wake source | Events | Wakeups |", "| --- | ---: | ---: |"])
            for key, source in report.sources.items():
                name = markdown_cell(f"{source.name} ({key})")
                lines.append(f"| {name} | {source.events} | {source.wakeups} |")
    return "\n".join(lines)


# All widths below count terminal cells, never ANSI escape sequences.
Span = tuple[str, str]
Line = list[Span]
INK = {"title": 6, "good": 2, "warn": 3, "bad": 1, "quiet": 8, "selected": 6}
AMBER = {**INK, "title": 3, "warn": 5, "selected": 3}
BAR = " ▏▎▍▌▋▊▉█"
SPARK = "▁▂▃▄▅▆▇█"


def clean(value: str) -> str:
    return "".join(c if c.isprintable() else " " for c in value).strip()


def cells(text: str) -> int:
    if text.isascii():
        return len(text)
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1
               for c in text)


def fold(text: str, width: int) -> list[str]:
    if text.isascii():
        return textwrap.wrap(text, width, break_on_hyphens=False) or [""]
    lines, used, start = [], 0, 0
    for i, char in enumerate(text):
        size = cells(char)
        if used + size > width:
            lines.append(text[start:i])
            start, used = i, 0
        used += size
    return [*lines, text[start:]]


class Paper:
    def __init__(self, width: int, graphic: bool = True):
        self.width = width
        self.graphic = graphic
        self.lines: list[Line] = []

    def line(self, *parts: str | Span) -> None:
        spans = [(p, "") if isinstance(p, str) else p for p in parts]
        text = "".join(value for value, _ in spans)
        if cells(text) > self.width:
            self.lines.extend([[(s, spans[0][1])] for s in fold(text, self.width)])
        else:
            self.lines.append(spans)

    def pair(self, left: str, right: str, tone: str = "", value_tone: str = "") -> None:
        gap = self.width - cells(left) - cells(right)
        if gap < 1:
            self.line((left, tone))
            self.line((right.rjust(self.width), value_tone))
        else:
            self.line((left, tone), " " * gap, (right, value_tone))

    def edge(self, top: bool) -> None:
        if self.graphic:
            stamp = "▀ " if top else "▄ "
            self.line(((stamp * self.width)[:self.width].rstrip(), "quiet"))

    def text(self, color: bool = False) -> str:
        def paint(value: str, tone: str) -> str:
            if not color or not tone or not value:
                return value
            color_code = 90 if tone == "quiet" else 30 + INK[tone]
            bold = "1;" if tone in {"title", "selected", "bad"} else ""
            return f"\033[{bold}{color_code}m{value}\033[0m"

        return "\n".join("".join(paint(*s) for s in line).rstrip() for line in self.lines)


def footer(paper: Paper) -> None:
    if paper.graphic:
        paper.line()
        author = f"Printed by {AUTHOR}"
        if paper.width >= len(author) + len(PROJECT) + 9:
            author = "▌▐█▍▌  " + author
        paper.pair(author, PROJECT, "title", "quiet")
        paper.edge(False)


def duration(power: Power) -> str:
    seconds = int(power.duration_s)
    hours, minutes = divmod(seconds // 60, 60)
    if hours:
        return f"{hours}h {minutes:02}m"
    if minutes:
        return f"{minutes}m {seconds % 60:02}s"
    if 0 < power.duration_s < 1:
        return "<1s"
    return f"{seconds}s"


def rate(watts: float | None, alternate: bool = False, signed: bool = False) -> str:
    if watts is None:
        return "n/a"
    sign = "+" if signed and watts >= 0 else ""
    if alternate:
        return f"{sign}{watts * 1000:,.0f} mW"
    return f"{sign}{watts:.2f} W"


def energy(mwh: float | None, alternate: bool) -> str:
    if mwh is None:
        return "n/a"
    return f"{mwh / 1000:,.3f} Wh" if alternate else f"{mwh:,.0f} mWh"


def level(percent: float | None) -> str:
    return f"{percent:.1f}%" if percent is not None else "n/a"


def tone(report: Report) -> str:
    return {"High drain": "bad", "Moderate drain": "warn", "Low drain": "good"}.get(
        report.power.verdict, "quiet")


def mode_tone(report: Report) -> str:
    return {"deep": "good", "s2idle": "warn"}.get(report.mode, "quiet")


def meter(value: float, maximum: float, width: int, style: str) -> Line:
    steps = round(min(1, max(0, value / maximum)) * width * 8)
    full, fraction = divmod(steps, 8)
    filled = "█" * full + (BAR[fraction] if fraction else "")
    return [(filled, style), ("·" * (width - len(filled)), "quiet")]


def sparkline(reports: list[Report]) -> str:
    values = [r.power.watts if r.power.rated else None for r in reversed(reports)]
    maximum = max((v for v in values if v is not None), default=0) or 1
    return "".join("·" if v is None else SPARK[round(7 * v / maximum)] for v in values)


def print_power(paper: Paper, report: Report, alternate: bool) -> None:
    p = report.power
    first, last = report.before.battery, report.after.battery
    if not first or not last or first.packs != last.packs:
        paper.pair("Battery", p.verdict, "title", "quiet")
        return
    col = 14 if paper.width >= 42 else 12
    paper.pair("Battery", f"{'Level':>10}{'Energy':>{col}}", "title", "quiet")
    for label, reading in [("Before", first), ("After", last)]:
        mwh = reading.energy_uwh / 1000 if reading.energy_uwh is not None else None
        paper.pair(label, f"{level(reading.percent):>10}{energy(mwh, alternate):>{col}}")
    points = f"{p.percent_points:.1f} pp" if p.percent_points is not None else "n/a"
    paper.pair("Net use", f"{points:>10}{energy(p.energy_mwh, alternate):>{col}}", "", "title")
    value = rate(p.watts, alternate)
    style = tone(report)
    space = paper.width - len(p.verdict) - len(value) - 4
    if paper.graphic and p.rated and p.watts is not None and space >= 6:
        paper.line((p.verdict, style), "  ", *meter(p.watts, 2, space, style), "  ", (value, style))
    else:
        paper.pair(p.verdict, value, style, style)
    if p.estimated:
        paper.line(("Energy estimate uses the battery's design voltage.", "quiet"))


def print_sources(paper: Paper, report: Report, details: bool = False) -> None:
    if not report.sources:
        if details:
            message = ("No counters increased." if report.before.wakeup and report.after.wakeup
                       else "No wake counters in these snapshots.")
            paper.pair("Wake sources", message, "title", "quiet")
        return
    paper.pair("Wake sources", f"{'Events':>8}{'Wakeups':>10}", "title", "quiet")
    sources = list(report.sources.items())
    names = Counter(s.name for _, s in sources)
    largest = max(s.events for _, s in sources) or 1
    for key, source in (sources if details else sources[:3]):
        name = clean(source.name)
        if details or names[source.name] > 1:
            name += f"  {clean(key)}"
        totals = f"{source.events:>8}{source.wakeups:>10}"
        if paper.graphic and not details and cells(name) <= paper.width // 3 and paper.width >= 42:
            width = paper.width - 18 - paper.width // 3 - 2
            paper.line(name, " " * (paper.width // 3 - cells(name) + 2),
                       *meter(source.events, largest, width, "title"), totals)
        else:
            paper.pair(name, totals)
    if details:
        paper.line(("Wakeups count signals that could interrupt suspend.", "quiet"))
    elif len(sources) > 3:
        paper.line((f"{len(sources) - 3} more in the inspector.", "quiet"))


def print_usb(paper: Paper, report: Report, details: bool) -> None:
    counts = report.counts
    summary = ", ".join(f"{n} {s.lower()}" for s, n in counts.items() if s != "Present in both")
    if not summary:
        summary = f"{len(report.rows)} present in both" if report.rows else "No devices captured"
    paper.pair("USB", summary, "title", "quiet")
    for row in report.rows:
        device = row.after or row.before
        assert device is not None
        name = clean(device.name or (row.before.name if row.before else "")) or "Unknown device"
        style = {"Returned": "good", "Missing": "bad", "New": "warn"}.get(row.status, "quiet")
        paper.pair(f"{device.port:<4} {name}", row.status, "", style)
        if details:
            addresses = [f"{d.bus:03}:{d.address:03}" if d else "absent" for d in (row.before, row.after)]
            paper.pair(f"   {device.vendor}:{device.product}", " to ".join(addresses), "quiet", "quiet")
            for event in row.events:
                paper.line((f"   {event.node}  {event.label}", "warn" if event.kind == "error" else "quiet"))
    for note in report.notes:
        paper.line((note, "warn"))


def print_trend(paper: Paper, reports: list[Report], alternate: bool) -> None:
    recent = reports[:min(24, paper.width - 16)]
    paper.pair("Recent draw", sparkline(recent), "title", "title")
    current, previous = reports[:2]
    now, then = current.power.watts, previous.power.watts
    if now is not None and then is not None and current.power.rated and previous.power.rated:
        paper.pair("Since previous receipt", rate(now - then, alternate, True))


def render(report: Report, width: int = 64, *, graphic: bool = True, alternate: bool = False,
           history: list[Report] | None = None, compact: bool = False) -> Paper:
    paper = Paper(width, graphic)
    if not compact:
        paper.edge(True)
    start, end = capture_time(report.before), capture_time(report.after)
    title = "Wake receipt" + (" (demo)" if report.demo else "")
    paper.pair("Capture window" if compact else title, end[:10], "title", "quiet")
    window = f"{start[11:16]} to {end[11:16]} UTC"
    if report.power.duration_s >= 86400:
        window = f"{start[:10]} to {end[:10]} UTC"
    mode = report.mode or "Mode unknown"
    if paper.width >= 54 and report.mode:
        modes = {"s2idle": "Suspend to idle", "deep": "Suspend to RAM", "shallow": "Standby"}
        mode = f"{modes[report.mode]}  {report.mode}"
    paper.pair(f"{window}  {duration(report.power)}", mode, "", mode_tone(report))
    paper.line()
    print_power(paper, report, alternate)
    if history and len(history) > 1 and graphic:
        paper.line()
        print_trend(paper, history, alternate)
    if report.sources:
        paper.line()
        print_sources(paper, report, details=not graphic)
    paper.line()
    print_usb(paper, report, details=not compact)
    if not compact:
        paper.line()
        paper.line((clean(report.source), "quiet"))
        if report.marker:
            paper.line((report.marker, "quiet"))
        footer(paper)
    return paper


def history_table(reports: list[Report], width: int, graphic: bool) -> Paper:
    paper = Paper(width, graphic)
    paper.edge(True)
    title = "Wake history" + (" (demo)" if reports[0].demo else "")
    label = "samples" if reports[0].demo else "saved"
    paper.pair(title, f"{len(reports)} {label}", "title", "quiet")
    if graphic and len(reports) > 1:
        print_trend(paper, reports, False)
    paper.line()
    wide = width >= 65
    short = width < 34
    start = f"{'End (UTC)':<{13 if short else 18}}{'Mode':<9}"
    paper.line((start + (f"{'Window':>8}{'Use (mWh)':>11}{'Loss (pp)':>10}" if wide else "")
                + f"{'Draw':>{width - len(start) - (29 if wide else 0)}}", "quiet"))
    for report in reports:
        p = report.power
        date = capture_time(report.after)[:16].replace("T", " ")
        fields = f"{date[5:] if short else date}  {report.mode or 'n/a':<9}"
        if wide:
            use = f"{p.energy_mwh:,.0f}" if p.energy_mwh is not None else "n/a"
            change = f"{p.percent_points:.1f}" if p.percent_points is not None else "n/a"
            fields += f"{duration(p):>8}{use:>11}{change:>10}"
        draw = rate(p.watts)
        if p.estimated and p.watts is not None:
            draw = "~" + draw
        paper.pair(fields.rstrip(), draw, "", tone(report))
    footer(paper)
    return paper


def compare_sheet(current: Report, other: Report, width: int, alternate: bool) -> Paper:
    paper = Paper(width)
    col = (width - 10) // 2
    paper.pair("Receipt", f"{'Selected':>{col}}{'Reference':>{col}}", "title", "quiet")
    pair = current, other
    for label, values in [
        ("End UTC", [capture_time(r.after)[:10] for r in pair]),
        ("Time", [capture_time(r.after)[11:16] for r in pair]),
        ("Mode", [r.mode or "unknown" for r in pair]),
        ("Window", [duration(r.power) for r in pair]),
        ("Used", [energy(r.power.energy_mwh, alternate) for r in pair]),
        ("Loss", [f"{r.power.percent_points:.1f} pp" if r.power.percent_points is not None else "n/a" for r in pair]),
        ("Draw", [rate(r.power.watts, alternate) for r in pair]),
        ("Missing", [str(r.counts["Missing"]) for r in pair]),
    ]:
        style = tone if label == "Draw" else mode_tone if label == "Mode" else None
        paper.line(label.ljust(width - col * 2),
                   *((v.rjust(col), style(r) if style else "") for v, r in zip(values, pair)))
    paper.line()
    for name, r in zip(("Selected", "Reference"), pair):
        watts = r.power.watts
        if watts is not None and r.power.rated:
            paper.line(f"{name:<11}", *meter(watts, 2, width - 11, tone(r)))
        else:
            paper.pair(name, r.power.verdict, "", "quiet")
    now, then = current.power.watts, other.power.watts
    if now is not None and then is not None and current.power.rated and other.power.rated:
        paper.pair("Difference", rate(now - then, alternate, True), "title", "title")
    if current.power.estimated or other.power.estimated:
        paper.line(("Includes an estimate based on design voltage.", "quiet"))
    return paper


@dataclass
class Inspector:
    index: int = 0
    pinned: int | None = None
    view: str = "receipt"
    scroll: int = 0
    alternate: bool = False
    theme: int = 0
    message: str = ""

    def handle(self, key: str, count: int, page: int, colors: bool) -> None:
        self.message = ""
        if key in ("h", "l", "KEY_LEFT", "KEY_RIGHT", "KEY_HOME", "KEY_END"):
            step = -1 if key in ("h", "KEY_LEFT") else 1
            self.index = max(0, min(count - 1, self.index + step))
            if key in ("KEY_HOME", "KEY_END"):
                self.index = 0 if key == "KEY_HOME" else count - 1
            self.scroll = 0
        elif key in ("KEY_DOWN", "KEY_UP", "KEY_NPAGE", "KEY_PPAGE"):
            step = {"KEY_DOWN": 1, "KEY_UP": -1, "KEY_NPAGE": page, "KEY_PPAGE": -page}[key]
            self.scroll = max(0, self.scroll + step)
        elif key in ("c", "d", "j", "?", "r", "\n", "\x1b", "\t"):
            views = ["receipt", "compare", "details", "journal"]
            target = {"c": "compare", "d": "details", "j": "journal", "?": "keys"}.get(key, "receipt")
            if key == "\t" and self.view in views:
                target = views[(views.index(self.view) + 1) % len(views)]
            self.view = "receipt" if target == self.view else target
            self.scroll = 0
        elif key == " ":
            self.pinned = None if self.pinned == self.index else self.index
            self.message = "Reference cleared" if self.pinned is None else "Pinned as the reference."
        elif key == "u":
            self.alternate = not self.alternate
            self.message = "Milliwatts and watt-hours" if self.alternate else "Watts and milliwatt-hours"
        elif key == "t":
            if colors:
                self.theme = (self.theme + 1) % 3
                self.message = ["Cool ink", "Amber ink", "Monochrome"][self.theme]
            else:
                self.message = "Color is off in this terminal."

    def content(self, reports: list[Report], width: int) -> Paper:
        report = reports[self.index]
        if self.view == "receipt":
            return render(report, width, alternate=self.alternate, compact=True)
        paper = Paper(width)
        if self.view == "compare":
            if len(reports) < 2:
                paper.line("Save a second receipt to compare draw.")
            elif self.pinned == self.index:
                paper.line("Use the arrow keys to select another receipt.")
            else:
                other = self.pinned if self.pinned is not None else self.index + 1
                if other == len(reports):
                    other = self.index - 1
                return compare_sheet(report, reports[other], width, self.alternate)
        elif self.view == "details":
            print_sources(paper, report, details=True)
            paper.line()
            print_usb(paper, report, details=True)
            paper.line()
            paper.line((f"Before  {capture_time(report.before)}", "quiet"))
            paper.line((f"After   {capture_time(report.after)}", "quiet"))
        elif self.view == "journal":
            if report.archived and report.source == JOURNAL:
                log, note = read_kernel_log(report.before, report.after, None, False)
                if log:
                    report.log, report.archived = log, False
                else:
                    report.source = note
            paper.line((clean(report.source), "title"))
            if report.archived and report.log:
                paper.line(("History keeps only suspend and USB evidence.", "quiet"))
            if report.marker:
                paper.line((report.marker, "quiet"))
            paper.line()
            for line in report.log.splitlines():
                style = "warn" if "error" in line else "title" if "PM: suspend" in line else ""
                paper.line((clean(line), style))
        else:
            paper.line(("Keyboard", "title"))
            for keys, action in [
                ("Left / right", "Newer / older receipt"), ("Home / End", "Newest / oldest"),
                ("Up / down", "Scroll the current view"), ("PgUp / PgDn", "Scroll one page"),
                ("Space", "Pin or clear the reference"), ("c", "Compare two receipts"),
                ("d", "Wake counters and USB events"), ("j", "Read the kernel log"),
                ("r / Esc", "Return to the receipt"), ("Tab", "Next view"),
                ("u", "Switch W and mWh to mW and Wh"), ("t", "Change the ink color"),
                ("e", "Save a text receipt here"), ("q", "Quit"),
            ]:
                paper.pair(keys, action, "title")
        return paper


def export_receipt(report: Report, alternate: bool) -> Path:
    stamp = capture_time(report.after)[:19].replace(":", "").replace("-", "")
    name = f"wake-{stamp}Z"
    paper = render(report, alternate=alternate, compact=True)
    title = "Wake receipt (demo)" if report.demo else "Wake receipt"
    snippet = f"{title}\n\n{paper.text()}"
    for number in range(100):
        suffix = f"-{number}" if number else ""
        path = Path(f"{name}{suffix}.txt")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(snippet + "\n")
        return path
    raise FileExistsError("No free receipt filename")


def sidebar(reports: list[Report], state: Inspector, height: int) -> list[Line]:
    width = 25
    paper = Paper(width)
    paper.pair("History", f"{state.index + 1} / {len(reports)}", "title", "quiet")
    limit = max(1, height - 3)
    start = max(0, min(state.index - limit // 2, len(reports) - limit))
    shown = reports[start:start + limit]
    if len(shown) > 1:
        paper.pair("Draw", sparkline(shown[:width - 5]), "quiet", "title")
    else:
        paper.line()
    paper.line()
    for i, report in enumerate(shown, start):
        marker = "*" if i == state.pinned else " "
        date = capture_time(report.after)[5:10]
        label = f"{marker}{date}  {report.mode or 'n/a':<7}"
        value = rate(report.power.watts, state.alternate)
        if len(value) > width - 1 - len(label):
            label = f"{marker}{date} "
        if len(value) > width - 1 - len(label):
            value = "n/a"
        if i == state.index:
            paper.line(("›" + label + value.rjust(width - 1 - len(label)), "selected"))
        else:
            paper.pair(" " + label, value, "", tone(report))
    if len(paper.lines) + 3 <= height and len(reports) > 1:
        paper.line()
        if state.pinned is not None:
            paper.pair("Reference", capture_time(reports[state.pinned].after)[:10], "quiet")
        else:
            paper.pair("Space", "Pin reference", "title")
    return paper.lines


def inspect_history(reports: list[Report], selected: int = 0) -> int:
    try:
        import curses
    except ImportError:
        raise ValueError("interactive mode needs Python's curses module") from None

    def browse(screen) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        curses.set_escdelay(40)
        colors = color_allowed() and curses.has_colors() and curses.COLORS >= 8
        if colors:
            try:
                curses.use_default_colors()
                for code in set(INK.values()) | set(AMBER.values()):
                    if code < min(curses.COLORS, curses.COLOR_PAIRS):
                        curses.init_pair(code, code, -1)
            except curses.error:
                colors = False
        state = Inspector(index=selected)
        body = None
        layout = None

        def draw(y: int, x: int, line: Line) -> None:
            for value, role in line:
                if not value:
                    continue
                attr = curses.A_NORMAL
                if role in ("title", "selected", "bad"):
                    attr |= curses.A_BOLD
                if role == "selected":
                    attr |= curses.A_REVERSE
                if colors and state.theme != 2 and role:
                    code = (INK if state.theme == 0 else AMBER)[role]
                    if code < min(curses.COLORS, curses.COLOR_PAIRS):
                        attr |= curses.color_pair(code)
                try:
                    screen.addstr(y, x, value, attr)
                except curses.error:
                    # A resize can arrive between getmaxyx() and the last write.
                    return
                x += cells(value)

        while True:
            rows, columns = screen.getmaxyx()
            screen.erase()
            width = min(104, columns - 2)
            pad = (columns - width) // 2
            small = rows < 12 or width < 34
            if small:
                message = "q quits. Resize to 36 x 12."
                draw(0, 0, [(message[:max(0, columns - 1)], "title")])
            else:
                header = Paper(width)
                header.edge(True)
                title = "Wake receipt" + (" (demo)" if reports[state.index].demo else "")
                if width >= 70:
                    tabs = [("r", "Receipt"), ("c", "Compare"), ("d", "Details"), ("j", "Journal")]
                    labels = [(f" {key} {name} ", "selected" if state.view == name.lower() else "")
                              for key, name in tabs]
                    header.line((title.ljust(width - sum(len(v) for v, _ in labels)), "title"), *labels)
                else:
                    header.pair(title, f"{state.view.capitalize()} {state.index + 1}/{len(reports)}", "title")
                for y, line in enumerate(header.lines):
                    draw(y, pad, line)
                bottom = Paper(width)
                hints = "← → browse   ↑ ↓ scroll   u units   t theme   e export   ? keys   q quit"
                if width < len(hints):
                    hints = "← → browse   Tab view   ? keys   q quit"
                if width < len(hints):
                    hints = "← → browse   Tab view   ?   q quit"
                credit = Paper(width)
                footer(credit)
                page = rows - len(header.lines) - len(credit.lines)
                if page > 18:
                    page -= 1
                left = 29 if width >= 70 else 0
                if left:
                    for y, line in enumerate(sidebar(reports, state, page), len(header.lines)):
                        draw(y, pad, line)
                # Scrolling a long journal should only redraw the visible rows.
                current = (state.index, state.view, state.pinned, state.alternate, width)
                if body is None or current != layout:
                    body = state.content(reports, width - left)
                    layout = current
                state.scroll = min(state.scroll, max(0, len(body.lines) - page))
                visible = body.lines[state.scroll:state.scroll + page]
                for y, line in enumerate(visible, len(header.lines)):
                    draw(y, pad + left, line)
                if state.message:
                    bottom.line((fold(state.message, width)[0], "title"))
                elif len(body.lines) > page:
                    position = f"{state.scroll + 1}-{state.scroll + page}/{len(body.lines)}"
                    hint = "←→ browse  ↑↓ scroll  ? keys  q quit"
                    if len(hint) + len(position) + 1 > width:
                        hint = "←→ move ↑↓ scroll ? q"
                    bottom.pair(hint, position, "title", "quiet")
                else:
                    bottom.line((hints, "title"))
                for y, line in enumerate([*bottom.lines, *credit.lines[1:]], rows - len(credit.lines)):
                    draw(y, pad, line)
            screen.refresh()
            key = screen.get_wch()
            if isinstance(key, int):
                key = curses.keyname(key).decode("ascii", "replace")
            if key in ("q", "Q", "\x03"):
                return
            if small or key == "KEY_RESIZE":
                continue
            if key == "e":
                try:
                    state.message = f"Saved {export_receipt(reports[state.index], state.alternate)}"
                except OSError as exc:
                    state.message = f"Export failed: {clean(str(exc))}"
            else:
                state.handle(key, len(reports), page, colors)

    try:
        curses.wrapper(browse)
    except curses.error as exc:
        raise ValueError(f"cannot start the terminal inspector: {exc}") from None
    except KeyboardInterrupt:
        return 130
    return 0


def color_allowed() -> bool:
    return "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"


def terminal_output() -> bool:
    return sys.stdout.isatty() and (sys.stdout.encoding or "").lower() == "utf-8"


class ReceiptParser(argparse.ArgumentParser):
    def format_help(self) -> str:
        help_text = super().format_help()
        if set(sys.argv) & {"--plain", "--json"}:
            return help_text
        if not terminal_output():
            return f"{help_text}\nPrinted by {AUTHOR}   {PROJECT}\n"
        page = Paper(terminal_width())
        page.edge(True)
        for line in help_text.rstrip().splitlines():
            role = "title" if line.endswith(":") or line.startswith("usage:") else ""
            page.line((line, role))
        footer(page)
        return page.text(color_allowed()) + "\n"


def terminal_width() -> int:
    return max(30, min(68, shutil.get_terminal_size().columns - 2))


def arguments() -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    options = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    output = options.add_mutually_exclusive_group()
    output.add_argument("-i", "--interactive", action="store_true", help="browse receipts with the keyboard")
    output.add_argument("--plain", action="store_true", help="print text without colors or graphics")
    output.add_argument("--json", action="store_true", help="print structured JSON")
    output.add_argument("--markdown", action="store_true", help="print a Markdown report for a bug tracker")
    options.add_argument("--history-dir", type=Path, metavar="DIR", help="read or save receipts in DIR")
    examples = ("Run without a command to print the latest saved receipt. "
                "Try the inspector with wake-receipt --demo -i.")
    parser = ReceiptParser(description=__doc__, parents=[options], epilog=examples, allow_abbrev=False)
    parser.add_argument("--demo", action="store_true", help="try eight sample receipts offline")
    commands = parser.add_subparsers(dest="command", title="commands")
    snapshot = commands.add_parser("snapshot", help="print USB, battery and wake data as JSON")
    snapshot.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    snapshot.add_argument("--sysfs", type=Path, default=SYSFS, help="USB devices directory (default: %(default)s)")
    report = commands.add_parser("receipt", help="compare two snapshots", parents=[options],
                                 epilog="Redirect the receipt to a file to get Markdown. Use --save to keep it in history.")
    report.add_argument("before", type=Path)
    report.add_argument("after", type=Path)
    report.add_argument("--save", action="store_true", help="keep this pair in local history")
    log_options = report.add_mutually_exclusive_group()
    log_options.add_argument("--kernel-log", type=Path, help="read a kernel text log for this capture window")
    log_options.add_argument("--no-journal", action="store_true", help="skip the kernel journal lookup")
    history = commands.add_parser("history", help="list saved receipts, newest first", parents=[options])
    history.add_argument("--demo", action="store_true", default=argparse.SUPPRESS, help="list sample receipts")
    for command in (parser, snapshot, report, history):
        # Keep argparse's own color support on Python 3.14+ out of script output.
        command.color = False
        if terminal_output():
            command.formatter_class = partial(argparse.HelpFormatter, width=terminal_width())
            if terminal_width() < 60:
                command.usage = "%(prog)s [options]" + {
                    parser: " [command]", report: " before after",
                }.get(command, "")
    args = parser.parse_args()
    formats = [name for name in ("interactive", "plain", "json", "markdown") if getattr(args, name, False)]
    if len(formats) > 1:
        parser.error("choose one output format")
    args.format = formats[0] if formats else None
    if args.demo and args.command not in (None, "history"):
        parser.error("use --demo on its own or with history")
    if args.command == "snapshot" and args.format not in (None, "json"):
        parser.error("snapshot always prints JSON")
    if args.format == "interactive" and (not sys.stdin.isatty() or not sys.stdout.isatty()
                                         or os.environ.get("TERM") in (None, "dumb")):
        parser.error("interactive mode needs a terminal on stdin and stdout")
    if args.format == "interactive" and not terminal_output():
        parser.error("interactive mode needs a UTF-8 terminal")
    return parser, args


def empty_history(graphic: bool) -> None:
    if not graphic:
        print("No saved receipts. Use 'wake-receipt receipt BEFORE AFTER --save'.", file=sys.stderr)
        return
    paper = Paper(terminal_width())
    paper.edge(True)
    paper.pair("Wake receipt", "No saved receipts", "title", "quiet")
    for label, command in [("Before suspend", "snapshot > before.json"),
                           ("After wake", "snapshot > after.json"),
                           ("Save the pair", "receipt before.json after.json --save"),
                           ("Try the inspector with sample data", "--demo -i")]:
        paper.line()
        paper.line((label, "quiet"))
        paper.line(f"wake-receipt {command}")
    footer(paper)
    print(paper.text(color_allowed()))


def run(args: argparse.Namespace) -> int:
    if args.command == "snapshot":
        print(snapshot_json(capture(args.sysfs)))
        return 0
    interactive = args.format == "interactive"
    listing = args.command == "history"
    graphic = args.format is None and terminal_output()
    directory = getattr(args, "history_dir", None) or history_dir()
    selected = 0
    if args.command == "receipt":
        before, after = read_snapshot(args.before), read_snapshot(args.after)
        check_pair(before, after)
        log, note = read_kernel_log(before, after, args.kernel_log, args.no_journal)
        current = analyze(before, after, log, note)
        if args.save:
            save_report(current, directory)
        reports = [current]
        if interactive:
            reports.extend(r for r in load_history(directory) if r.key != current.key)
            reports.sort(key=lambda r: r.after.captured_us, reverse=True)
            selected = reports.index(current)
        elif graphic and args.save:
            recent = load_history(directory, limit=24, until=after.captured_us)
            reports.extend(r for r in recent if r.key != current.key)
    else:
        limit = None if listing or interactive else 24 if graphic else 1
        reports = demo_history() if args.demo else load_history(directory, limit)
    if args.format == "json":
        if listing:
            print(json.dumps([r.to_dict() for r in reports], indent=2))
        else:
            print(json.dumps(reports[selected].to_dict() if reports else None, indent=2))
        return 0
    if not reports:
        empty_history(graphic or interactive)
        return 0
    if interactive:
        return inspect_history(reports, selected)
    width = terminal_width() if graphic else 68
    if listing and args.format != "markdown":
        output = history_table(reports, width, graphic).text(graphic and color_allowed())
    elif args.format == "markdown" or (not graphic and args.format is None):
        output = "\n\n".join(markdown(r) for r in (reports if listing else [reports[selected]]))
    else:
        paper = render(reports[selected], width, graphic=graphic, history=reports[selected:])
        output = paper.text(graphic and color_allowed())
    print(output)
    return 0


def main() -> int:
    parser, args = arguments()
    try:
        return run(args)
    except BrokenPipeError:
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {clean(str(exc))}\n")


if __name__ == "__main__":
    sys.exit(main())
