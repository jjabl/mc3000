#!/usr/bin/env python3
"""Make the patched firmware from the stock 1.27 image. Needs only Python.

    python3 firmware/extract_stock.py MC3000_Firmware_Update__V1.27.zip
    python3 firmware/patch/apply.py

reads firmware/mc3000_rom_v1.27.hex, applies usb_slot_select.patch.json (the assembled
form of usb_slot_select.s) and writes firmware/mc3000_rom_v1.27_usbslot.hex. Both the
stock image and the result are checked against known hashes."""
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from hexfile import read_hex, sha256, write_hex

STOCK = HERE.parent / "mc3000_rom_v1.27.hex"
OUT = HERE.parent / "mc3000_rom_v1.27_usbslot.hex"
PATCH = HERE / "usb_slot_select.patch.json"


def apply(stock: bytearray, patch: dict) -> bytearray:
    if sha256(stock) != patch["stock_sha256"]:
        raise SystemExit("the stock image is not the firmware 1.27 this patch was made for; refusing")
    img = bytearray(stock)
    for ch in patch["changes"]:
        off, old, new = ch["offset"], bytes.fromhex(ch["old"]), bytes.fromhex(ch["new"])
        if off == len(img) and not old:
            img += new                                    # appended after the stock image
        elif img[off:off + len(old)] == old and len(old) == len(new):
            img[off:off + len(new)] = new
        else:
            raise SystemExit(f"unexpected bytes at offset {off:#x}; refusing")
    if sha256(img) != patch["patched_sha256"]:
        raise SystemExit("patched image does not match the expected hash; refusing")
    return img


if __name__ == "__main__":
    if not STOCK.exists():
        raise SystemExit(f"{STOCK} not found: run firmware/extract_stock.py first")
    write_hex(OUT, apply(read_hex(STOCK), json.loads(PATCH.read_text())))
    print("wrote", OUT)
