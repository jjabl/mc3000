# MC3000 protocol notes

Learned from one charger (bootloader 1.4, firmware 1.14 and 1.27), from reading SkyRC's Windows
programs and from the 1.27 firmware image. Treat it as observations, not a specification.

## USB device

HID, vendor 0x0000, product 0x0001, "STM32 Custm HID", 64-byte reports without report ids, in both
normal and bootloader mode. Bootloader mode: hold Enter while applying power (blank screen).

## Bootloader (firmware update)

The first byte of each report is the command. The application area starts at 0x08004000 and the
image is sent in 1 KB blocks, padded with 0xFF to a whole number of blocks.

| Cmd | Meaning | Payload | Reply |
|---|---|---|---|
| 0 | get info | | `00 <version> ...`; version 14 means 1.4 |
| 1 | start update | size (4 bytes, big endian), sum of all image bytes (4 bytes) | echo |
| 2 | start block | offset (4 bytes), length 1024 (2 bytes) | echo of 7 bytes, then byte 7 = 1 |
| 3 | data | 31 image bytes per report, 34 reports per block | none until the block is complete |
| 4 | get result | | `04 01` when the checksum matched |
| 5 | run application | | |

SkyRC's updater accepts bootloader versions 14 and 11 only, waits about 0.2 to 0.3 s for each
reply and sends data on a 10 ms timer, which is why it fails with "start vector err1" on some
machines. `tools/mc3000_flash.py` waits for each reply.

In normal mode the updater first sends `0F 03 88 00 88 FF FF`, which makes the application jump
to the bootloader.

## USB commands in normal mode

Request: `0F <len> <body...> <sum of body> FF FF`, where len is the body length plus one. Replies
start with the opcode and have no `0F` prefix. The charger sends no acknowledgement for commands
that change something. USB is ignored while a Bluetooth client is active.

| Body | Meaning |
|---|---|
| `55 00 <slot>` | slot status |
| `5F 00 <slot>` | stored program of a slot |
| `5A 00` | system settings |
| `11 00 <slot> ...` | write a program to a slot |
| `05 <mask>` | start. Stock: all slots, mask ignored. Patched: bit 0 = slot 1 ... bit 3 = slot 4, 0 = all |
| `FE <mask>` | stop, same rule; 0x0F is also "all" |
| `88 00` | jump to bootloader |

Status reply (`55`): [1] slot, [2] chemistry, [3] mode, [4] cycle count, [5] status (0 standby,
1 charge, 2 discharge, 3 rest, 4 finished, 128+ errors), [6:8] seconds, [8:10] mV, [10:12] mA,
[12:14] mAh, [14:16] temperature in tenths of a degree, [16:18] internal resistance in mΩ.
All 16-bit values are big endian. An empty slot floats at about 1 V and the reply reports that
voltage (the Bluetooth reply sends 0 instead). Patched firmware adds [28]: 1 = slot empty,
2 = cell present; stock leaves it 0.

Program write (`11 00 <slot>` followed by): chemistry, capacity (2), mode, charge mA (2),
discharge mA (2), discharge cut mV (2), charge end mV (2), termination mA (2), discharge reduce
mA (2), cycles, charge rest (min), discharge rest (min), cycle mode, -dV (mV), trickle (10 mA
units), 0, cut temperature, cut time in minutes (2), restart/keep mV (2).

Stored program reply (`5F`): [3] chemistry, [4] mode, [5:7] capacity, [7:9] charge mA, [9:11]
discharge mA, [11:13] discharge cut mV, [13:15] charge end mV, [15:17] termination mA, [17:19]
reduce mA, [19] cycles, [20] charge rest, [21] cycle mode, [22] -dV, [23] trickle/10, [24:26]
keep mV, [26] cut temperature, [27:29] cut time, [31] discharge rest.

System reply (`5A`): [8] 1 = Fahrenheit, [27].[28] firmware version (1 and 27 for 1.27).

Chemistry codes: 0 LiIon, 1 LiFe, 2 LiIo4.35, 3 NiMH, 4 NiCd, 5 NiZn, 6 Eneloop, 7 RAM, 8 LTO.

## Bluetooth

Service ffe0, characteristic ffe1, 20-byte frames `0F <opcode> ... <sum>`; the opcodes are the
same numbers as over USB, with a slot mask for start (05), stop (FE) and program write (11, sent
as two frames). See `mc3000/protocol.py` and the projects credited in the README.

## Firmware 1.27 addresses used by the patch

Image base 0x08004000, stock image 88396 bytes.

| Address | What |
|---|---|
| 0x08016988 | USB command handler |
| 0x08016a02 | its start case (hook) |
| 0x080169ea | its stop case (hook) |
| 0x08015b48 | Bluetooth command handler; start loop at 0x08015c48, stop at 0x08015cf6 |
| 0x080134b4 | activate stored programs for slots first..last |
| 0x080163cc / 0x08016524 | store a program received over USB / Bluetooth |
| 0x20001b90 | received USB frame |
| 0x20002a98 | stored programs, 34 bytes per slot |
| 0x2000121c | run state, 38 bytes per slot; byte 0 = 1 while running |
| 0x200012b4 | slot records, 520 bytes per slot; byte 0 non-zero when a cell is present |
| 0x20001ad4 | settings |
