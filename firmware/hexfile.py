"""Intel HEX <-> flat image for the MC3000 application area (starts at 0x08004000)."""
import hashlib
import pathlib

BASE = 0x08004000


def read_hex(path) -> bytearray:
    mem, upper = {}, 0
    for line in pathlib.Path(path).read_text().split():
        b = bytes.fromhex(line[1:])
        assert sum(b) & 0xFF == 0, "bad checksum in hex file"
        addr, typ, data = int.from_bytes(b[1:3], "big"), b[3], b[4:-1]
        if typ == 0:
            for i, v in enumerate(data):
                mem[upper + addr + i] = v
        elif typ == 4:
            upper = int.from_bytes(data, "big") << 16
    lo, hi = min(mem), max(mem)
    assert lo == BASE, f"image starts at {lo:#x}, expected {BASE:#x}"
    return bytearray(mem.get(a, 0xFF) for a in range(lo, hi + 1))


def write_hex(path, img) -> None:
    out, upper = [], None

    def rec(addr, typ, data):
        b = bytes([len(data)]) + addr.to_bytes(2, "big") + bytes([typ]) + bytes(data)
        out.append(":" + (b + bytes([-sum(b) & 0xFF])).hex().upper())

    for off in range(0, len(img), 16):
        a = BASE + off
        if a >> 16 != upper:
            upper = a >> 16
            rec(0, 4, upper.to_bytes(2, "big"))
        rec(a & 0xFFFF, 0, img[off:off + 16])
    rec(0, 1, b"")
    pathlib.Path(path).write_text("\n".join(out) + "\n")


def sha256(img) -> str:
    return hashlib.sha256(bytes(img)).hexdigest()
