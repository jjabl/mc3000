#!/usr/bin/env python3
"""Get the stock MC3000 firmware 1.27 image out of SkyRC's own updater.

SkyRC ships the firmware inside its Windows updater (MC3000_Firmware_Update__V1.27.zip,
from the MC3000 downloads on skyrc.com) as plain Intel HEX text. This script copies that
text out, so the image can be flashed from Linux with tools/mc3000_flash.py:

    python3 firmware/extract_stock.py MC3000_Firmware_Update__V1.27.zip

writes firmware/mc3000_rom_v1.27.hex. Nothing is executed; the updater is only read."""
import pathlib
import sys
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from hexfile import read_hex, sha256

STOCK_SHA256 = "df65fc92eaa0042bfc1a86bd531738a086e917246877ba9d65bf27aa3de2f6cb"          # of the flat image, firmware 1.27
START, END = b":020000040800F2", b":00000001FF"
OUT = pathlib.Path(__file__).resolve().parent / "mc3000_rom_v1.27.hex"


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    src = pathlib.Path(sys.argv[1])
    blobs = []
    if zipfile.is_zipfile(src):
        with zipfile.ZipFile(src) as z:
            blobs = [z.read(i) for i in z.infolist() if i.filename.lower().endswith(".exe")]
    else:
        blobs = [src.read_bytes()]
    for data in blobs:
        a = data.find(START)
        b = data.find(END, a) if a >= 0 else -1
        if b < 0:
            continue
        OUT.write_bytes(data[a:b + len(END)] + b"\r\n")
        digest = sha256(read_hex(OUT))
        if digest != STOCK_SHA256:
            print(f"wrote {OUT}, but it is NOT the 1.27 image this project knows (sha256 {digest}).")
            print("Do not apply the patch to it.")
            return 1
        print(f"wrote {OUT} (stock firmware 1.27, verified)")
        return 0
    print("no firmware image found in", src)
    return 1


if __name__ == "__main__":
    sys.exit(main())
