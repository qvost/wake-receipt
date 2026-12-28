# USB wake receipt

- Before capture: 2026-12-28T06:32:54.396977Z
- After capture: 2026-12-28T06:32:54.474893Z
- Kernel evidence: Supplied kernel log. Suspend entry and exit found.

2 returned, 1 missing, 0 present in both, 0 new.

| Status | Device | USB ID | Port path | Before bus:address | After bus:address | Kernel evidence |
| --- | --- | --- | --- | --- | --- | --- |
| Missing | USB Audio Interface | `1235:8211` | `2.4` | `001:006` | Absent | `1-2.4` Disconnect #6<br>`5-2.4` Descriptor read failed (-71)<br>`5-2.4` Address #11 rejected (-71)<br>`5-2.4` Unable to enumerate |
| Returned | USB Dock | `2109:2817` | `2` | `001:004` | `005:008` | `1-2` Disconnect #4<br>`5-2` Enumeration started #8<br>`5-2` Detected 2109:2817 |
| Returned | USB Keyboard | `046d:c31c` | `2.3` | `001:005` | `005:010` | `1-2.3` Disconnect #5<br>`5-2.3` Enumeration started #10 |

- USB events without a unique match: 1.

## Power

- Capture window: <1s
- Suspend mode: deep
