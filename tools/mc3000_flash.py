#!/usr/bin/env python3
"""Flash MC3000 application firmware through the charger's USB bootloader.

Speaks the same protocol as SkyRC's Windows updater (read from
MC3000_Firmware_Update__V1.27.exe), but waits for every acknowledgement
instead of giving up after ~0.3 s.

Put the charger in bootloader mode first: hold Enter while plugging in power
(screen stays blank), then connect USB.

    mc3000_flash.py info                      # harmless: ask the bootloader its version
    mc3000_flash.py flash firmware.hex --yes  # erase and write the application

Only the application area (0x08004000 up) is written. The bootloader-update
path of the original tool is deliberately not implemented.
"""
import argparse
import glob
import os
import select
import sys
import time

APP_BASE = 0x08004000
MAX_SIZE = 112640          # limit enforced by the original updater
BLOCK = 1024
CHUNK = 31                 # firmware bytes per packet
REPORT = 64                # HID report payload size

CMD_INFO, CMD_START, CMD_VECTOR, CMD_CODE, CMD_RESULT, CMD_EXEC = range(6)
OK_BOOT_VERSIONS = (14, 11)   # the only ones the original updater accepts


class FlashError(Exception):
    pass


def find_hidraw() -> str:
    for dev in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            uevent = open(os.path.join(dev, "device", "uevent")).read()
        except OSError:
            continue
        if "HID_ID=0003:00000000:00000001" in uevent.upper():
            return "/dev/" + os.path.basename(dev)
    raise FlashError("no MC3000 (USB 0000:0001) found; is it plugged in, in bootloader mode?")


def load_hex(path: str) -> bytes:
    """Intel HEX -> image starting at APP_BASE, padded like the original tool."""
    buf = bytearray(b"\xff" * 131072)
    upper, top = 0, 0
    for n, line in enumerate(open(path), 1):
        line = line.strip()
        if not line:
            continue
        if line[0] != ":":
            raise FlashError(f"{path}:{n}: not an Intel HEX line")
        raw = bytes.fromhex(line[1:])
        if sum(raw) & 0xFF:
            raise FlashError(f"{path}:{n}: bad checksum")
        count, addr, rtype, data = raw[0], (raw[1] << 8) | raw[2], raw[3], raw[4:-1]
        if len(data) != count:
            raise FlashError(f"{path}:{n}: bad length")
        if rtype == 4:
            upper = ((data[0] << 8) | data[1]) << 16
        elif rtype == 0:
            off = upper + addr - APP_BASE
            if off < 0:
                raise FlashError(f"{path}:{n}: data below 0x{APP_BASE:08x}; not an application image")
            buf[off:off + count] = data
            top = max(top, off + count)
    size = top + BLOCK - (top % BLOCK)     # the original always rounds up, even when aligned
    if size > MAX_SIZE:
        raise FlashError(f"image too large ({size} > {MAX_SIZE})")
    image = bytes(buf[:size])
    sp = int.from_bytes(image[0:4], "little")
    reset = int.from_bytes(image[4:8], "little")
    if not (0x20000000 <= sp <= 0x20010000 and APP_BASE <= reset < APP_BASE + size):
        raise FlashError(f"image does not start with a plausible vector table (sp={sp:#x} reset={reset:#x})")
    return image


class Boot:
    def __init__(self, path: str, log):
        self.fd = os.open(path, os.O_RDWR)
        self.log = log

    def close(self):
        os.close(self.fd)

    def send(self, payload: bytes, quiet=False):
        pkt = payload.ljust(REPORT, b"\0")
        if not quiet:
            self.log(f"tx {pkt[:16].hex()}")
        os.write(self.fd, b"\0" + pkt)     # leading 0 = HID report id

    def recv(self, timeout: float):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return None
        data = os.read(self.fd, 256)
        self.log(f"rx {data[:16].hex()}")
        return data

    def drain(self):
        n = 0
        while self.recv(0) is not None:
            n += 1
        return n

    def request(self, payload: bytes, accept, timeout: float, what: str) -> bytes:
        self.send(payload)
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise FlashError(f"{what}: no answer within {timeout:.0f} s")
            data = self.recv(left)
            if data is None:
                continue
            verdict = accept(data)
            if verdict is True:
                return data
            if verdict is False:
                raise FlashError(f"{what}: unexpected answer {data[:16].hex()}")
            # verdict None: unrelated packet, keep waiting

    def info(self) -> int:
        def accept(d):
            if d[0] != CMD_INFO:
                return None
            return True
        d = self.request(bytes([CMD_INFO]), accept, 3, "get info")
        if d[2:5] != b"\x55\x55\x55":
            raise FlashError(f"get info: this is not the bootloader answering ({d[:8].hex()}); "
                             "power the charger up with Enter held")
        return d[1]


def flash(boot: Boot, image: bytes, data_gap: float, block_gap: float):
    ver = boot.info()
    print(f"bootloader version {ver // 10}.{ver % 10}")
    if ver not in OK_BOOT_VERSIONS:
        raise FlashError("the original updater refuses this bootloader version; stopping")

    size, checksum = len(image), sum(image) & 0xFFFFFFFF
    start = bytes([CMD_START]) + size.to_bytes(4, "big") + checksum.to_bytes(4, "big")
    print(f"start: {size} bytes, checksum {checksum:#010x}")
    boot.request(start, lambda d: True if d[:9] == start else (None if d[0] != CMD_START else False),
                 30, "start update")

    blocks = size // BLOCK
    t0 = time.monotonic()
    for b in range(blocks):
        off = b * BLOCK
        vec = bytes([CMD_VECTOR]) + off.to_bytes(4, "big") + BLOCK.to_bytes(2, "big")

        def accept(d, vec=vec):
            if d[:7] != vec:
                return None
            return d[7] == 1
        boot.request(vec, accept, 20, f"block {b} start")
        for i in range(off, off + BLOCK, CHUNK):
            boot.send(bytes([CMD_CODE]) + image[i:min(i + CHUNK, off + BLOCK)], quiet=True)
            time.sleep(data_gap)
            boot.drain()
        time.sleep(block_gap)
        print(f"\rblock {b + 1}/{blocks}  {100 * (b + 1) // blocks}%  {time.monotonic() - t0:.0f}s", end="", flush=True)
    print()

    boot.request(bytes([CMD_RESULT]),
                 lambda d: None if d[0] != CMD_RESULT else d[1] == 1, 30, "verify result")
    print("bootloader reports the image is good; starting it")
    boot.send(bytes([CMD_EXEC]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["info", "flash", "check"])
    ap.add_argument("hexfile", nargs="?")
    ap.add_argument("--device", help="hidraw device (default: find 0000:0001)")
    ap.add_argument("--yes", action="store_true", help="really erase and write")
    ap.add_argument("--data-gap", type=float, default=0.02, help="seconds between data packets")
    ap.add_argument("--block-gap", type=float, default=0.15, help="seconds after each 1 KB block")
    ap.add_argument("--log", default="mc3000_flash.log")
    a = ap.parse_args()

    logf = open(a.log, "a")
    logf.write(f"\n=== {time.strftime('%F %T')} {' '.join(sys.argv[1:])}\n")

    def log(msg):
        logf.write(f"{time.monotonic():.3f} {msg}\n")
        logf.flush()

    try:
        image = None
        if a.action in ("flash", "check"):
            if not a.hexfile:
                ap.error("a firmware .hex file is required")
            image = load_hex(a.hexfile)
            print(f"image: {len(image)} bytes ({len(image) // BLOCK} blocks), "
                  f"checksum {sum(image) & 0xFFFFFFFF:#010x}")
            if a.action == "check":
                return 0
        boot = Boot(a.device or find_hidraw(), log)
        try:
            boot.drain()
            if a.action == "info":
                ver = boot.info()
                print(f"bootloader version {ver // 10}.{ver % 10}")
                return 0
            if not a.yes:
                ap.error("flash erases the charger's application; pass --yes to proceed")
            flash(boot, image, a.data_gap, a.block_gap)
            print("done")
        finally:
            boot.close()
    except FlashError as e:
        log(f"ERROR {e}")
        print(f"\nERROR: {e}", file=sys.stderr)
        return 1
    except PermissionError as e:
        print(f"ERROR: {e}\n(the hidraw device needs root or a udev rule)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
