"""SkyRC MC3000 Bluetooth (BLE) protocol: frames, parsing, and slot programs.

Pure functions only -- no I/O -- so this file is the piece to port to a phone app.

Protocol facts come from public reverse-engineering work (kroimon/skyrc-ble,
kolinger/skyrc-mc3000, nietonchique/mc3000-mcp notes); see README.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"
CHAR_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"
BLE_NAMES = ("SimpleBLEPeripheral", "Charger", "HitecCharger")

MAGIC = 0x0F
OP_START = 0x05
OP_SET_PROGRAM = 0x11
OP_STATUS = 0x55
OP_VERSION = 0x57
OP_BASIC = 0x61
OP_STOP = 0xFE

SLOTS = 4
FRAME_LEN = 20
PROGRAM_LEN = 40

CHEMISTRIES = {
    0: "LiIon",
    1: "LiFe",
    2: "LiIo4.35",
    3: "NiMH",
    4: "NiCd",
    5: "NiZn",
    6: "Eneloop",
    7: "RAM",
}
CHEM_CODE = {name: code for code, name in CHEMISTRIES.items()}
LITHIUM = {0, 1, 2}
NICKEL = {3, 4, 6}

MODE_CHARGE, MODE_REFRESH, MODE_STORAGE_BREAKIN, MODE_DISCHARGE, MODE_CYCLE = range(5)
CYCLE_MODES = ["C>D", "C>D>C", "D>C", "D>C>D"]

ST_STANDBY, ST_CHARGE, ST_DISCHARGE, ST_PAUSE, ST_DONE = range(5)
STATUS_NAMES = {
    0: "Standby",
    1: "Charging",
    2: "Discharging",
    3: "Resting",
    4: "Finished",
    128: "Input voltage low",
    129: "Input voltage high",
    130: "ADC error (MCP3424-1)",
    131: "ADC error (MCP3424-2)",
    132: "Cell contact lost",
    133: "Check voltage",
    134: "Capacity cut-off reached",
    135: "Time cut-off reached",
    136: "Charger too hot",
    137: "Battery too hot",
    138: "Short circuit",
    139: "Wrong polarity",
    140: "Bad battery (high IR)",
}

# Per-chemistry voltage envelope (mV). `target`/`cut` are defaults; `max_target`
# and `min_cut` are hard limits enforced by Program.validate().
CHEM_LIMITS = {
    "LiIon":    dict(target=4200, cut=3000, keep=4100, storage=3700, max_target=4200, min_cut=2500, rest_min=2000, rest_max=4300),
    "LiFe":     dict(target=3600, cut=2500, keep=3450, storage=3300, max_target=3650, min_cut=2000, rest_min=1800, rest_max=3750),
    "LiIo4.35": dict(target=4350, cut=3000, keep=4250, storage=3800, max_target=4350, min_cut=2500, rest_min=2000, rest_max=4450),
    "NiMH":     dict(target=1650, cut=1000, keep=1000, storage=None, max_target=1700, min_cut=800,  rest_min=0,    rest_max=1700),
    "NiCd":     dict(target=1650, cut=1000, keep=1000, storage=None, max_target=1700, min_cut=800,  rest_min=0,    rest_max=1700),
    "Eneloop":  dict(target=1650, cut=1000, keep=1000, storage=None, max_target=1700, min_cut=800,  rest_min=0,    rest_max=1700),
    "NiZn":     dict(target=1900, cut=1300, keep=1200, storage=None, max_target=1950, min_cut=1100, rest_min=0,    rest_max=2000),
    "RAM":      dict(target=1650, cut=900,  keep=1200, storage=None, max_target=1700, min_cut=800,  rest_min=0,    rest_max=1750),
}
MAX_CHARGE_MA = 3000
MAX_DISCHARGE_MA = 2000
MIN_CURRENT_MA = 50


def mode_name(chem_code: int, mode: int) -> str:
    if mode == MODE_STORAGE_BREAKIN:
        return "Break-in" if chem_code in NICKEL else "Storage"
    return {0: "Charge", 1: "Refresh", 3: "Discharge", 4: "Cycle"}.get(mode, f"Mode {mode}")


class ProgramError(ValueError):
    """A program that must not be sent to the charger."""


@dataclass
class Program:
    """Everything the charger needs to run one slot. All fields are explicit --
    nothing is inherited from whatever was stored in the slot before."""

    chemistry: str
    mode: int
    charge_ma: int = 1000
    discharge_ma: int = 500
    capacity_mah: int = 0          # capacity cut-off; 0 = off (nominal capacity for break-in)
    target_mv: int | None = None   # charge end voltage (storage target in Storage mode)
    cut_mv: int | None = None      # discharge end voltage
    end_ma: int | None = None      # Li: charge termination current
    reduce_ma: int | None = None   # discharge reduce current (== discharge_ma -> off)
    keep_mv: int | None = None     # restart / keep voltage
    cycles: int = 1
    cycle_mode: str = "C>D>C"
    charge_rest_min: int | None = None
    discharge_rest_min: int | None = None
    delta_peak_mv: int = 3         # NiMH/NiCd -dV
    trickle_ma: int = 0
    cut_temp_c: int = 45
    cut_time_min: int = 0          # 0 = off

    def __post_init__(self):
        if self.chemistry not in CHEM_LIMITS:
            raise ProgramError(f"unknown chemistry {self.chemistry!r}")
        lim = CHEM_LIMITS[self.chemistry]
        li = self.chem_code in LITHIUM
        if self.target_mv is None:
            self.target_mv = lim["storage"] if (li and self.mode == MODE_STORAGE_BREAKIN) else lim["target"]
        if self.cut_mv is None:
            self.cut_mv = lim["cut"]
        if self.keep_mv is None:
            self.keep_mv = min(lim["keep"], self.target_mv - 50) if li else lim["keep"]
        if self.end_ma is None:
            self.end_ma = max(50, self.charge_ma // 10) if li else 50
        if self.reduce_ma is None:
            self.reduce_ma = self.discharge_ma
        rests = {MODE_REFRESH: (30, 60), MODE_CYCLE: (20, 10)}
        if self.is_breakin:
            rests[self.mode] = (60, 60)
        c_rest, d_rest = rests.get(self.mode, (0, 0))
        if self.charge_rest_min is None:
            self.charge_rest_min = c_rest
        if self.discharge_rest_min is None:
            self.discharge_rest_min = d_rest

    @property
    def chem_code(self) -> int:
        return CHEM_CODE[self.chemistry]

    @property
    def is_breakin(self) -> bool:
        return self.chem_code in NICKEL and self.mode == MODE_STORAGE_BREAKIN

    @property
    def charges(self) -> bool:
        return self.mode != MODE_DISCHARGE

    @property
    def discharges(self) -> bool:
        return self.mode in (MODE_REFRESH, MODE_DISCHARGE, MODE_CYCLE) or self.mode == MODE_STORAGE_BREAKIN

    def validate(self) -> None:
        lim = CHEM_LIMITS[self.chemistry]
        errs = []
        if self.mode not in range(5):
            errs.append(f"unknown mode {self.mode}")
        if self.mode == MODE_STORAGE_BREAKIN and self.chem_code not in LITHIUM | NICKEL:
            errs.append(f"{self.chemistry} has no storage/break-in mode")
        if not MIN_CURRENT_MA <= self.charge_ma <= MAX_CHARGE_MA:
            errs.append(f"charge current {self.charge_ma} mA outside {MIN_CURRENT_MA}-{MAX_CHARGE_MA}")
        if not MIN_CURRENT_MA <= self.discharge_ma <= MAX_DISCHARGE_MA:
            errs.append(f"discharge current {self.discharge_ma} mA outside {MIN_CURRENT_MA}-{MAX_DISCHARGE_MA}")
        if not lim["min_cut"] < self.target_mv <= lim["max_target"]:
            errs.append(f"target {self.target_mv} mV not allowed for {self.chemistry} (max {lim['max_target']})")
        if not lim["min_cut"] <= self.cut_mv < self.target_mv:
            errs.append(f"discharge cut {self.cut_mv} mV not allowed for {self.chemistry} (min {lim['min_cut']})")
        if not 0 < self.keep_mv <= lim["max_target"]:
            errs.append(f"keep/restart voltage {self.keep_mv} mV out of range")
        if not 0 < self.end_ma <= self.charge_ma:
            errs.append("termination current must be 1..charge current")
        if not 0 < self.reduce_ma <= self.discharge_ma:
            errs.append("discharge reduce current must be 1..discharge current")
        if not 0 <= self.capacity_mah <= 50000:
            errs.append("capacity cut-off out of range")
        if self.is_breakin and self.capacity_mah < 100:
            errs.append("break-in needs the cell's nominal capacity")
        if not 1 <= self.cycles <= 99:
            errs.append("cycles must be 1-99")
        if self.cycle_mode not in CYCLE_MODES:
            errs.append(f"unknown cycle mode {self.cycle_mode!r}")
        if self.is_breakin and self.cycle_mode not in ("C>D>C", "D>C>D"):
            errs.append("break-in supports only C>D>C or D>C>D")
        if not 20 <= self.cut_temp_c <= 70:
            errs.append("temperature cut-off must be 20-70 °C")
        if not 0 <= self.cut_time_min <= 1440:
            errs.append("time cut-off must be 0-1440 min")
        if not 0 <= self.delta_peak_mv <= 20 or not 0 <= self.trickle_ma <= 300:
            errs.append("-dV or trickle out of range")
        for name in ("charge_rest_min", "discharge_rest_min"):
            if not 0 <= getattr(self, name) <= 240:
                errs.append(f"{name} must be 0-240")
        if errs:
            raise ProgramError("; ".join(errs))

    def check_resting_voltage(self, mv: int) -> None:
        """Refuse a program whose chemistry is implausible for the cell in the slot."""
        lim = CHEM_LIMITS[self.chemistry]
        if mv < 100:
            raise ProgramError("no battery detected in this slot")
        if mv > lim["rest_max"]:
            raise ProgramError(
                f"slot reads {mv / 1000:.2f} V, too high for a {self.chemistry} cell -- wrong chemistry?")
        if mv < lim["rest_min"]:
            raise ProgramError(
                f"slot reads {mv / 1000:.2f} V, too low for a {self.chemistry} cell "
                f"(wrong chemistry, or an over-discharged cell)")

    def max_current_ma(self) -> int:
        return max(self.charge_ma if self.charges else 0, self.discharge_ma if self.discharges else 0)

    def describe(self) -> str:
        m = mode_name(self.chem_code, self.mode)
        parts = [self.chemistry, m]
        if self.is_breakin:
            parts.append(f"{self.capacity_mah} mAh nominal, {self.cycle_mode}")
        else:
            if self.charges:
                what = "to" if self.mode != MODE_STORAGE_BREAKIN else "storage at"
                parts.append(f"charge {self.charge_ma} mA {what} {self.target_mv / 1000:.2f} V")
            if self.discharges and self.mode != MODE_STORAGE_BREAKIN:
                parts.append(f"discharge {self.discharge_ma} mA to {self.cut_mv / 1000:.2f} V")
            if self.mode == MODE_CYCLE:
                parts.append(f"{self.cycles}× {self.cycle_mode}")
        return " · ".join(parts)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Program":
        names = cls.__dataclass_fields__
        unknown = set(d) - set(names)
        if unknown:
            raise ProgramError(f"unknown program fields: {sorted(unknown)}")
        try:
            return cls(**d)
        except TypeError as e:
            raise ProgramError(str(e)) from None


# ---------------------------------------------------------------- frames

def checksum(data: bytes) -> int:
    return sum(data) & 0xFF


def frame(opcode: int, payload: bytes = b"") -> bytes:
    body = bytes([MAGIC, opcode]) + payload
    body = body.ljust(FRAME_LEN - 1, b"\0")
    return body + bytes([checksum(body)])


def cmd_status(slot: int) -> bytes:
    return frame(OP_STATUS, bytes([_slot(slot)]))


def cmd_start(slot: int) -> bytes:
    return frame(OP_START, bytes([1 << _slot(slot)]))


def cmd_stop(slot: int) -> bytes:
    # One slot per frame: a 0x0F "all" mask does not stop anything.
    return frame(OP_STOP, bytes([1 << _slot(slot)]))


def cmd_version() -> bytes:
    return frame(OP_VERSION)


def cmd_basic() -> bytes:
    return frame(OP_BASIC)


def _slot(slot: int) -> int:
    if slot not in range(SLOTS):
        raise ValueError(f"slot must be 0-3, got {slot}")
    return slot


def c_to_f(c: int) -> int:
    return round(c * 9 / 5 + 32)


def program_fields(p: Program, fahrenheit: bool = False) -> dict:
    """The values the charger stores for a program, as it wants them on the wire."""
    p.validate()
    if p.is_breakin:
        cycle_mode = 0 if p.cycle_mode == "C>D>C" else 1
    else:
        cycle_mode = CYCLE_MODES.index(p.cycle_mode)
    return {
        "chem": p.chem_code, "mode": p.mode, "capacity": p.capacity_mah, "charge": p.charge_ma,
        "discharge": p.discharge_ma, "target": p.target_mv, "cut": p.cut_mv, "end": p.end_ma,
        "reduce": p.reduce_ma, "charge_rest": p.charge_rest_min, "cycles": p.cycles, "cycle_mode": cycle_mode,
        "delta_peak": p.delta_peak_mv if p.chem_code in NICKEL else 0, "trickle": p.trickle_ma // 10,
        "keep": p.keep_mv, "cut_temp": c_to_f(p.cut_temp_c) if fahrenheit else p.cut_temp_c,
        "cut_time": 0 if p.is_breakin else p.cut_time_min, "discharge_rest": p.discharge_rest_min,
    }


def cmd_set_program(slot: int, p: Program, fahrenheit: bool = False) -> bytes:
    """40-byte program frame (sent as two 20-byte writes). Validates first."""
    f = program_fields(p, fahrenheit)
    b = bytearray(PROGRAM_LEN)
    b[0], b[1], b[2] = MAGIC, OP_SET_PROGRAM, 1 << _slot(slot)
    b[3], b[4] = f["chem"], f["mode"]
    for pos, key in ((5, "capacity"), (7, "charge"), (9, "discharge"), (11, "target"),
                     (13, "cut"), (15, "end"), (17, "reduce")):
        b[pos:pos + 2] = f[key].to_bytes(2, "big")
    b[19], b[20], b[21], b[22], b[23] = f["charge_rest"], f["cycles"], f["cycle_mode"], f["delta_peak"], f["trickle"]
    b[24:26] = f["keep"].to_bytes(2, "big")
    b[26] = f["cut_temp"]
    b[27:29] = f["cut_time"].to_bytes(2, "big")
    b[29] = f["discharge_rest"]
    b[39] = checksum(b[:39])
    return bytes(b)


@dataclass
class SlotStatus:
    slot: int
    chem_code: int
    mode: int
    count: int
    status: int
    seconds: int
    mv: int
    ma: int
    mah: int
    temp: int
    ir_mohm: int | None
    led: int = 0
    chemistry: str = field(init=False)
    mode_name: str = field(init=False)
    status_name: str = field(init=False)

    def __post_init__(self):
        self.chemistry = CHEMISTRIES.get(self.chem_code, f"Type {self.chem_code}")
        self.mode_name = mode_name(self.chem_code, self.mode)
        self.status_name = STATUS_NAMES.get(self.status, f"Error {self.status}")

    @property
    def active(self) -> bool:
        return self.status in (ST_CHARGE, ST_DISCHARGE, ST_PAUSE)

    @property
    def error(self) -> bool:
        return self.status >= 128


def valid(data: bytes) -> bool:
    return len(data) >= 3 and data[0] == MAGIC and checksum(data[:-1]) == data[-1]


def parse_status(data: bytes) -> SlotStatus:
    if len(data) != FRAME_LEN or data[1] != OP_STATUS or not valid(data):
        raise ValueError(f"bad status frame {data.hex()}")
    u16 = lambda i: int.from_bytes(data[i:i + 2], "big")
    ir = u16(16)
    return SlotStatus(slot=data[2], chem_code=data[3], mode=data[4], count=data[5], status=data[6],
                      seconds=u16(7), mv=u16(9), ma=u16(11), mah=u16(13), temp=data[15],
                      ir_mohm=None if ir in (0, 1, 0xFFFF) else ir, led=data[18])


def parse_version(data: bytes) -> str:
    # The version frame's checksum is known to be wrong in firmware; don't check it.
    if len(data) < 17 or data[1] != OP_VERSION:
        raise ValueError(f"bad version frame {data.hex()}")
    return f"{data[14]}.{data[15]:02d}"


def parse_basic(data: bytes) -> dict:
    if len(data) != FRAME_LEN or data[1] != OP_BASIC or not valid(data):
        raise ValueError(f"bad settings frame {data.hex()}")
    return {"fahrenheit": data[2] == 1, "input_mv": int.from_bytes(data[7:9], "big")}


def is_ack(data: bytes, opcode: int, mask: int) -> bool:
    return (len(data) == FRAME_LEN and valid(data) and data[1] == opcode
            and data[2] == mask and data[3:6] == b"\xf0\xff\xff")


def ack(opcode: int, mask: int) -> bytes:
    return frame(opcode, bytes([mask, 0xF0, 0xFF, 0xFF]))


# ---------------------------------------------------------------- USB
# The charger is also a USB HID device (64-byte reports). The layouts below were read
# out of firmware 1.27 itself. Replies carry no magic byte: they start with the opcode.
# Stock firmware starts and stops ALL slots over USB whatever is sent; the slot mask in
# usb_cmd_start/usb_cmd_stop needs the patched firmware in firmware/patch/.

USB_REPORT_LEN = 64
OP_USB_SYSTEM = 0x5A
OP_USB_GET_PROGRAM = 0x5F


def usb_frame(body: bytes) -> bytes:
    """0F <len> <body...> <sum of body> FF FF, padded to one report."""
    body = bytes(body)
    pkt = bytes([MAGIC, len(body) + 1]) + body + bytes([checksum(body), 0xFF, 0xFF])
    return pkt.ljust(USB_REPORT_LEN, b"\0")


def usb_cmd_status(slot: int) -> bytes:
    return usb_frame([OP_STATUS, 0, _slot(slot)])


def usb_cmd_system() -> bytes:
    return usb_frame([OP_USB_SYSTEM, 0])


def usb_cmd_get_program(slot: int) -> bytes:
    return usb_frame([OP_USB_GET_PROGRAM, 0, _slot(slot)])


def usb_cmd_start(slot: int) -> bytes:
    return usb_frame([OP_START, 1 << _slot(slot)])


def usb_cmd_stop(slot: int) -> bytes:
    return usb_frame([OP_STOP, 1 << _slot(slot)])


def usb_cmd_set_program(slot: int, p: Program, fahrenheit: bool = False) -> bytes:
    f = program_fields(p, fahrenheit)
    w = lambda key: f[key].to_bytes(2, "big")
    body = (bytes([OP_SET_PROGRAM, 0, _slot(slot), f["chem"]]) + w("capacity") + bytes([f["mode"]])
            + w("charge") + w("discharge") + w("cut") + w("target") + w("end") + w("reduce")
            + bytes([f["cycles"], f["charge_rest"], f["discharge_rest"], f["cycle_mode"], f["delta_peak"],
                     f["trickle"], 0, f["cut_temp"]]) + w("cut_time") + w("keep"))
    return usb_frame(body)


def usb_parse_program(data: bytes) -> dict:
    """The stored program of a slot, in the same terms as program_fields()."""
    if len(data) < 32 or data[0] != OP_USB_GET_PROGRAM:
        raise ValueError(f"bad program reply {data[:32].hex()}")
    u16 = lambda i: int.from_bytes(data[i:i + 2], "big")
    return {
        "chem": data[3], "mode": data[4], "capacity": u16(5), "charge": u16(7), "discharge": u16(9),
        "cut": u16(11), "target": u16(13), "end": u16(15), "reduce": u16(17), "cycles": data[19],
        "charge_rest": data[20], "cycle_mode": data[21], "delta_peak": data[22], "trickle": data[23],
        "keep": u16(24), "cut_temp": data[26], "cut_time": u16(27), "discharge_rest": data[31],
    }


def usb_parse_status(data: bytes) -> SlotStatus:
    if len(data) < 28 or data[0] != OP_STATUS or data[1] not in range(SLOTS):
        raise ValueError(f"bad status reply {data[:28].hex()}")
    u16 = lambda i: int.from_bytes(data[i:i + 2], "big")
    ir = u16(16)
    st = SlotStatus(slot=data[1], chem_code=data[2], mode=data[3], count=data[4], status=data[5],
                    seconds=u16(6), mv=u16(8), ma=u16(10), mah=u16(12), temp=round(u16(14) / 10),
                    ir_mohm=None if ir in (0, 1, 0xFFFF) else ir)
    # An empty slot floats at about 1 V and the stock reply reports just that. The patched firmware
    # adds byte 28: 1 = empty, 2 = cell present (0 = stock, unknown). Report an empty slot as 0 V,
    # which is what the charger itself sends over Bluetooth.
    if data[28] == 1 and not st.active:
        st.mv = 0
    return st


def usb_parse_system(data: bytes) -> dict:
    if len(data) < 29 or data[0] != OP_USB_SYSTEM:
        raise ValueError(f"bad settings reply {data[:32].hex()}")
    return {"fahrenheit": data[8] == 1, "firmware": f"{data[27]}.{data[28]:02d}"}
