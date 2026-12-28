#!/usr/bin/env python3
"""Capture Linux USB devices and write a suspend/resume receipt."""

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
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
class Snapshot:
    captured_us: int
    boot_id: str | None
    roots: dict[int, str]
    devices: list[Device]
    skipped: int = 0


def optional_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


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
    return Snapshot(time.time_ns() // 1_000, boot_id if UUID.fullmatch(boot_id) else None,
                    roots, devices, skipped)


def snapshot_json(snapshot: Snapshot) -> str:
    return json.dumps({"version": 1, **asdict(snapshot)}, indent=2)


def natural(value: object, minimum: int = 1) -> bool:
    return type(value) is int and value >= minimum


def read_snapshot(path: Path) -> Snapshot:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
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
        return Snapshot(captured_us, boot_id, {int(bus): root for bus, root in roots.items()}, parsed, skipped)
    except (OSError, ValueError, OverflowError) as exc:
        raise ValueError(f"cannot read snapshot {path}: {exc}") from None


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


def parse_log(log: str) -> tuple[list[Event], str]:
    lines = [re.sub(r"^(?:<\d+>)?\s*(?:\[\s*\d+\.\d+\]\s*)?", "", line).strip()
             for line in log.splitlines()]
    entries = [i for i, line in enumerate(lines) if line.startswith("PM: suspend entry")]
    exits = [i for i, line in enumerate(lines) if line == "PM: suspend exit"]
    if len(entries) > 1 or len(exits) > 1 or (entries and exits and exits[0] < entries[0]):
        return [], "Suspend markers do not identify a single cycle. USB events were omitted."
    if entries and exits:
        note = "Suspend entry and exit found."
    elif entries or exits:
        note = "Only one suspend marker found."
    else:
        note = "No suspend entry or exit marker found."
    start = entries[0] if entries else 0
    events = [event for line in lines[start:] if (event := event_from_line(line)) is not None]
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
    return result.stdout, "Kernel journal filtered to the shared boot and capture window."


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


def receipt(before: Snapshot, after: Snapshot, log: str, source_note: str) -> str:
    bus_pairs, unmatched_roots = match_buses(before, after)
    rows = compare(before, after, bus_pairs)
    events, marker_note = parse_log(log) if log else ([], "")
    unattributed = attach_events(rows, events, bus_pairs)
    counts = Counter(row.status for row in rows)
    lines = [
        "# USB wake receipt", "",
        f"- Before capture: {capture_time(before)}",
        f"- After capture: {capture_time(after)}",
        f"- Kernel evidence: {source_note}" + (f" {marker_note}" if marker_note else ""),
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
        order = {"Missing": 0, "Returned": 1, "Present in both": 2, "New": 3}
        for row in sorted(rows, key=lambda row: order[row.status]):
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
    notes = []
    if before.skipped or after.skipped:
        notes.append(f"Unreadable USB entries skipped: {before.skipped} before and {after.skipped} after. Missing counts may be inaccurate.")
    if unmatched_roots:
        notes.append("Some root hubs could not be matched. A bus number change can make a device appear missing or new.")
    if unattributed:
        notes.append(f"USB events without a unique match: {unattributed}.")
    if notes:
        lines.extend(["", *(f"- {note}" for note in notes)])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot", help="capture USB devices as JSON")
    snapshot.add_argument("--sysfs", type=Path, default=SYSFS, help="USB devices directory (default: %(default)s)")
    report = commands.add_parser("receipt", help="compare two snapshots and print Markdown")
    report.add_argument("before", type=Path)
    report.add_argument("after", type=Path)
    log_options = report.add_mutually_exclusive_group()
    log_options.add_argument("--kernel-log", type=Path, help="kernel text log for this capture window")
    log_options.add_argument("--no-journal", action="store_true", help="skip kernel journal lookup")
    args = parser.parse_args()
    try:
        if args.command == "snapshot":
            output = snapshot_json(capture(args.sysfs))
        else:
            before, after = read_snapshot(args.before), read_snapshot(args.after)
            if before.boot_id and after.boot_id and before.boot_id != after.boot_id:
                raise ValueError("snapshots are from different boots")
            if after.captured_us < before.captured_us:
                raise ValueError("after capture precedes before capture")
            log, note = read_kernel_log(before, after, args.kernel_log, args.no_journal)
            output = receipt(before, after, log, note)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
