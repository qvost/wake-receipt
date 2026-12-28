# wake-receipt

Compare Linux USB topology before and after suspend, correlate the diff with kernel messages from the same boot, and print a Markdown receipt you can paste into a bug report.

Zero third-party dependencies. Runs on Python 3.10+ and reads sysfs and `journalctl --dmesg` directly.

## Install

Install the single-file script directly into `~/.local/bin`:

```sh
mkdir -p ~/.local/bin
curl -fsSL https://raw.githubusercontent.com/qvost/wake-receipt/main/wake_receipt.py -o ~/.local/bin/wake-receipt
chmod +x ~/.local/bin/wake-receipt
```

Direct file link: https://raw.githubusercontent.com/qvost/wake-receipt/main/wake_receipt.py

Or clone and symlink:

```sh
git clone https://github.com/qvost/wake-receipt.git
cd wake-receipt
mkdir -p ~/.local/bin
ln -sf "$PWD/wake_receipt.py" ~/.local/bin/wake-receipt
```

Make sure `~/.local/bin` is on your `PATH`.

## Usage

Take a snapshot before sleep, take another after wake, then build the receipt:

```sh
wake-receipt snapshot > before.json
# suspend and wake your machine
wake-receipt snapshot > after.json
wake-receipt receipt before.json after.json
```

Useful flags for `receipt`:
- `--kernel-log FILE` reads a saved kernel log instead of calling `journalctl`.
- `--no-journal` skips kernel log lookup completely.

Status labels in the receipt:
- **Returned.** The bus or device address changed, or the log recorded a disconnect or re-enumeration.
- **Present in both.** The address stayed the same with no reconnect evidence.
- **Missing** and **New.** The device appeared in only the first or second snapshot.

## Privacy and limits

`wake-receipt` ignores USB serial attributes and prints only recognized event lines. Still review product names before sharing a report publicly. Identical models swapped onto the same physical port look the same to sysfs, and port errors alone do not prove why a device disappeared.

## Try the offline fixture

```sh
./wake-receipt snapshot --sysfs fixtures/dock-cycle/before/sys/bus/usb/devices > /tmp/before.json
./wake-receipt snapshot --sysfs fixtures/dock-cycle/after/sys/bus/usb/devices > /tmp/after.json
./wake-receipt receipt /tmp/before.json /tmp/after.json --kernel-log fixtures/dock-cycle/kernel.log
```

## Tests

```sh
python3 -B -m unittest discover -s tests -v
```

Tests run against local sysfs fixtures and a stubbed journal without touching the host system.
