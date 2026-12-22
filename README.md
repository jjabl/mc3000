# mc3000

A local web app for the SkyRC MC3000 battery charger, over Bluetooth or USB, plus the
tools that came out of making it work: a Linux firmware flasher that succeeds where
SkyRC's Windows updater fails, and a small firmware patch that lets USB start and stop
single slots.

Direct connection to the charger with no reliance on the official app.

**This is a hobby project, not affiliated with SkyRC. It controls a battery charger and
can replace its firmware. Read the safety section, and use it at your own risk.**

## If you are here because something does not work

| Symptom | Cause | What helps |
|---|---|---|
| Programs sent from an app over Bluetooth are ignored | Old firmware: 1.13 is reported to ignore them (not tested here); 1.27 accepts them | Update to 1.27 |
| SkyRC's Windows updater says "start vector err1" or stops at "Progressing: N" | The updater waits only about 0.3 s for each acknowledgement and sends data unpaced | Flash with `tools/mc3000_flash.py` (below) |
| The charger looks dead after a failed update | The application area is half-written; the bootloader is separate and intact | Bootloader mode + `tools/mc3000_flash.py` |
| USB "start" starts every slot | Stock firmware simulates the front-panel "all slots" key | The patch in `firmware/patch/` |
| USB commands get no answer | The charger ignores USB while anything is connected over Bluetooth | Disconnect the phone app |
| USB errors after the charger restarts | The host keeps a stale USB connection | Replug the USB cable |

## The app

- **Programs grouped by battery size** (AA, AAA, 18650/21700, LIR2032), split into charging and testing.
- **You always see what will start.** A confirm dialog lists every value, per slot. The complete program is written on every start; only the slots you confirm are touched.
- **Curves are kept.** Every run is logged to SQLite with voltage, current, capacity and temperature, and stays in History after the cell is removed.
- **Optional cell tracking.** A cell is a size, a marker colour and a number. The app shows how each was last left and its last capacity test, and fits the safety capacity cut-off to the cell's nominal capacity.

```
./run.sh --sim     # simulated charger, to look around
./run.sh           # real charger over Bluetooth
./run.sh --usb     # real charger over USB (needs the patched firmware)
```

Then open http://127.0.0.1:8300. `--host 0.0.0.0` serves it to the local network. **There is no
login**: anyone who can reach the page can start and stop slots, so never expose it to the internet.
Data lives in `~/.local/share/mc3000/mc3000.db` (`--db PATH` to change).

Bluetooth: close the phone app first, the charger accepts one connection. USB on Linux needs access
to the charger's hidraw device, e.g. a udev rule:

```
KERNEL=="hidraw*", ATTRS{idVendor}=="0000", ATTRS{idProduct}=="0001", MODE="0660", GROUP="users"
```

`Dockerfile` and `docker-compose.yml` run the USB mode on a home server. The container is
privileged, because the charger's device number changes on every replug.

## Flashing firmware from Linux

`tools/mc3000_flash.py` speaks the USB bootloader's protocol and waits for every acknowledgement.

1. Get the stock image out of SkyRC's updater (download `MC3000_Firmware_Update__V1.27.zip` from SkyRC):
   `python3 firmware/extract_stock.py MC3000_Firmware_Update__V1.27.zip`
2. Remove all cells. Unplug the charger's power, hold **Enter**, plug power back in. The screen stays blank: that is bootloader mode. Connect USB.
3. `python3 tools/mc3000_flash.py info` should print the bootloader version.
4. `python3 tools/mc3000_flash.py flash firmware/mc3000_rom_v1.27.hex --yes` (about two minutes).

Only the application area is written; the bootloader is never touched, so a failed flash can be
repeated. Flashing resets the programs stored in the slots to the charger's defaults.

SkyRC's firmware is not included in this repository. It is their copyright; the script reads it
from the updater they distribute.

## Per-slot start and stop over USB (firmware patch)

Stock firmware 1.27 can only start or stop all slots at once over USB. `firmware/patch/` adds a
slot mask to the two USB commands, by transcribing the loops the firmware already uses for
Bluetooth. It also makes the USB status reply say whether a slot is empty (stock firmware reports
the floating voltage of an empty slot, about 1 V, as if a cell were there). 394 bytes are added in
the unused tail of the image and three instructions are redirected; the charging logic, cut-offs
and protections are not changed. With mask 0 the stock behaviour is
kept, so SkyRC's PC program still works.

```
python3 firmware/extract_stock.py MC3000_Firmware_Update__V1.27.zip
python3 firmware/patch/apply.py          # checks hashes, writes firmware/mc3000_rom_v1.27_usbslot.hex
python3 tools/mc3000_flash.py flash firmware/mc3000_rom_v1.27_usbslot.hex --yes
```

The patch applies only to the exact 1.27 image (verified by hash). `usb_slot_select.s` is the
commented source; `build.py` reassembles it. To go back, flash the stock image.

## Safety

- A program is checked against per-chemistry limits before anything is sent, and the slot's resting
  voltage must be plausible for the chemistry (a 3.7 V cell is refused a NiMH program and vice versa).
- Starting a slot is: write the program, confirm the charger stored it, start, read the status back.
  If the charger runs something else, or more current than the program allows, the slot is stopped.
- Over USB on **stock** firmware a start would start every slot. The app notices other slots
  starting, sends a stop and reports it, but those slots will have run for a second or two.
- Never charge non-rechargeable cells (CR2032 and the like). The LIR2032 programs use 50 mA, the
  charger's minimum, which is at or slightly above the usual maximum for those cells.
- Patched firmware is at your own risk. It was tested on one charger (bootloader 1.4, firmware 1.27).

## What has and has not been tested on real hardware

Tested on one MC3000: flashing stock and patched 1.27; status over Bluetooth and USB; writing
programs over Bluetooth and USB with readback; per-slot USB start and stop; NiMH charging.

Not yet tested on hardware: Li-ion storage mode (the storage voltage is sent in the charge-end
field, an assumption), LiFe / LiIo4.35 details, "capacity cut-off 0 = off" for Li-ion, break-in
and cycle programs, the LIR2032 programs, Fahrenheit display mode. Everything else is covered by
a simulator (`pytest tests`). Compare the charger's display with the confirm dialog the first
time you use a kind of program.

## Layout and protocol notes

`mc3000/protocol.py` is pure encode/decode/validation with no I/O. `charger.py` has the Bluetooth
and USB links, the simulator and the start sequence; `store.py` the database; `app.py` the poller
and HTTP API; `web/index.html` the UI. [docs/PROTOCOL.md](docs/PROTOCOL.md) documents the
bootloader protocol, the USB commands and the firmware addresses the patch relies on.

The Bluetooth protocol builds on public reverse engineering:
[kroimon/skyrc-ble](https://github.com/kroimon/skyrc-ble),
[kolinger/skyrc-mc3000](https://github.com/kolinger/skyrc-mc3000) and
[nietonchique/mc3000-mcp](https://github.com/nietonchique/mc3000-mcp).

## Licence

MIT, see [LICENSE](LICENSE). SkyRC and MC3000 are names of their respective owner.
