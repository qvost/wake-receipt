# wake-receipt

How much battery did your laptop use overnight? Did the USB audio interface come back? `wake-receipt` compares snapshots taken before and after suspend and checks the kernel log for that interval.

![Demo in the terminal inspector. The selected eight-hour session used 9,600 mWh at 1.20 W. The USB audio interface is missing.](docs/preview.png)

## Install

The executable is one Python file. It runs on Linux with Python 3.10 or newer and uses only the standard library. The inspector uses Python's optional `curses` module.

```sh
mkdir -p ~/.local/bin
curl -fsSL https://raw.githubusercontent.com/qvost/wake-receipt/main/wake_receipt.py -o ~/.local/bin/wake-receipt
chmod +x ~/.local/bin/wake-receipt
```

Add `~/.local/bin` to your `PATH` if needed. You can also [download the script](https://raw.githubusercontent.com/qvost/wake-receipt/main/wake_receipt.py) or run `./wake-receipt` in a clone.

Try the inspector with eight sample sessions. This works without a battery or journal access.

```sh
wake-receipt --demo -i
```

## Check a suspend cycle

Take the first snapshot just before suspend.

```sh
wake-receipt snapshot > before.json
```

Take the second snapshot as soon as the laptop wakes. Then print and save the receipt.

```sh
wake-receipt snapshot > after.json
wake-receipt receipt before.json after.json --save
```

Omit `--save` for a one-off comparison. Both snapshots can come from an older version of the script. If they lack power readings, the USB comparison still works.

```sh
wake-receipt                 # Latest saved receipt
wake-receipt history         # All saved receipts, newest first
wake-receipt -i              # Browse saved receipts
wake-receipt receipt before.json after.json -i  # Inspect a pair without saving it
```

## Use the inspector

Press Space to pin a receipt, move to another one, then press `c` to compare their average draw. With no pin, the inspector compares adjacent receipts.

| Key | Action |
| --- | --- |
| Left and right, or `h` and `l` | Select a newer or older receipt |
| Home and End | Jump to the newest or oldest receipt |
| Up and down, Page Up and Page Down | Scroll the view |
| Space | Pin the selected receipt or clear its pin |
| `c` | Compare the two receipts side by side |
| `d` | See all active wake sources, USB addresses and matched events |
| `j` | Inspect the kernel log |
| Tab | Cycle through the views |
| `r` or Escape | Return to the receipt |
| `u` | Switch between W and mWh, or mW and Wh |
| `t` | Switch between cool, amber and monochrome themes |
| `e` | Export a short text receipt in the current directory |
| `?` | Show the keys |
| `q` | Quit |

## Read the numbers

The capture window includes any time awake between snapshots. Average draw is the net energy used divided by that whole interval. The receipt shows battery loss in percentage points, or `pp`. A drop from 84% to 64.8% is 19.2 points. Negative use means the battery gained energy.

The script reads `energy_now` from the system batteries in `/sys/class/power_supply`. On machines that report charge, it estimates energy using `charge_now` and `voltage_min_design`. History marks estimates with `~`. If only capacity is available, you still get the percentage change. The script skips the energy comparison if the set of batteries changes.

The drain labels are a guide. Low is below 0.5 W, moderate starts at 0.5 W, and high starts at 1 W. The meter fills at 2 W. Charging, energy gains and windows under a minute get no severity rating. The sparkline runs oldest to newest and scales to the highest rated draw in the chart. A dot marks an unrated window.

A single pair of suspend markers in the log identifies the sleep mode. `s2idle` means suspend to idle and `deep` means suspend to RAM. An unknown mode means the log could not confirm one.

Wake sources come from `/sys/class/wakeup`. The receipt ranks increases in `wakeup_count`, then `event_count`. Wakeups count signals that could interrupt suspend. Events include signals while the machine was awake. The bars compare event counts. These counters alone cannot tell you which device woke the machine.

A USB device **returned** if its bus or address changed, or the log shows a disconnect or another enumeration at the same address. **Present in both** means the address stayed the same with no reconnect evidence. **Missing** and **new** mean the device appeared in only one snapshot. Identical models on the same port can look alike.

## Scripts and bug reports

```sh
wake-receipt receipt before.json after.json > report.md
wake-receipt receipt before.json after.json --plain
wake-receipt receipt before.json after.json --json
wake-receipt history --json
```

Redirecting a receipt gives you Markdown. Use `--markdown` to request it in a terminal. Redirecting history gives you a text table. `--plain` removes graphics and credits. `NO_COLOR=1` keeps the layout and disables color.

JSON contains `power.duration_s`, `power.energy_mwh`, `power.watts`, `power.percent_points`, `sleep_mode`, `wake_sources` and `usb`. Unknown measurements are `null`. The latest receipt is `null` when history is empty. History returns an array.

## Logs and privacy

By default, `receipt` asks `journalctl --dmesg` for the capture window if both boot IDs match. Use `--kernel-log FILE` to supply a kernel text log or `--no-journal` to skip the lookup. The journal view can show private log lines. Review device and wake-source names before sharing a receipt.

`--save` stores both snapshots and filtered suspend and USB evidence under `$XDG_STATE_HOME/wake-receipt` or `~/.local/state/wake-receipt`. Use `--history-dir DIR` to pick another directory. Saving the same capture pair updates its file. Delete that file to remove the receipt.

The script skips USB serial attributes. It keeps the full log out of history, JSON and exports. Opening the journal view for a saved system log requests that window again. If the journal has expired, or you supplied a file, you can still see the saved evidence. To read the full file again, run `receipt` with `--kernel-log FILE -i`.

## Replay the USB fixture

```sh
work=$(mktemp -d)
./wake-receipt snapshot --sysfs fixtures/dock-cycle/before/sys/bus/usb/devices > "$work/before.json"
./wake-receipt snapshot --sysfs fixtures/dock-cycle/after/sys/bus/usb/devices > "$work/after.json"
./wake-receipt receipt "$work/before.json" "$work/after.json" --kernel-log fixtures/dock-cycle/kernel.log
```

The dock and keyboard return. The audio interface fails to enumerate.

## Tests

```sh
python3 -B -m unittest discover -s tests -v
```

The tests use local fixtures, a stub journal and a pseudo-terminal. They never suspend the host.

Printed by [Siddid Pandey](https://github.com/qvost/wake-receipt).
