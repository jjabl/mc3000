#!/usr/bin/env python3
"""Assemble usb_slot_select.s and regenerate usb_slot_select.patch.json (for developers).

Needs clang, llvm-objcopy and llvm-objdump, and the stock image (see ../extract_stock.py).
Users only need apply.py."""
import json
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from hexfile import BASE, read_hex, sha256

STOCK = HERE.parent / "mc3000_rom_v1.27.hex"
CAVE, HOOKS = 0x1594C, {0xF46E: 6, 0x129EA: 4, 0x12A02: 4}

stock = read_hex(STOCK)
assert len(stock) == CAVE, f"unexpected stock image size {len(stock)}"
with tempfile.TemporaryDirectory() as t:
    obj, raw = f"{t}/p.o", f"{t}/p.bin"
    subprocess.run(["clang", "--target=thumbv7m-none-eabi", "-c", str(HERE / "usb_slot_select.s"), "-o", obj], check=True)
    relocs = subprocess.run(["llvm-objdump", "-r", obj], capture_output=True, text=True, check=True).stdout
    assert "R_ARM" not in relocs, "patch must assemble without relocations:\n" + relocs
    subprocess.run(["llvm-objcopy", "-O", "binary", "-j", ".text", obj, raw], check=True)
    code = pathlib.Path(raw).read_bytes()

img = bytearray(stock) + code[CAVE:]
changes = []
for off, n in HOOKS.items():
    changes.append({"offset": off, "old": stock[off:off + n].hex(), "new": code[off:off + n].hex()})
    img[off:off + n] = code[off:off + n]
changes.append({"offset": CAVE, "old": "", "new": code[CAVE:].hex()})
assert len(img) <= -(-len(stock) // 1024) * 1024, "patch does not fit in the image's last 1 KB block"
patch = {"firmware": "1.27", "base": hex(BASE), "stock_sha256": sha256(stock), "patched_sha256": sha256(img),
         "changes": changes}
(HERE / "usb_slot_select.patch.json").write_text(json.dumps(patch, indent=1) + "\n")
print(f"stock {len(stock)} bytes, patched {len(img)} bytes (+{len(img) - len(stock)})")
for ch in changes[:-1]:
    print(f"  {BASE + ch['offset']:#010x}: {ch['old']} -> {ch['new']}")
print("wrote usb_slot_select.patch.json; run apply.py to make the patched image")
