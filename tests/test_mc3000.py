import asyncio

import pytest

from mc3000 import protocol as P
from mc3000.app import Monitor
from mc3000.charger import Charger, ChargerError, SimLink
from mc3000.presets import BUILTIN
from mc3000.store import Store


def test_frames_match_reference_bytes():
    # Known-good frames from kroimon/skyrc-ble framing: magic, opcode, payload, sum.
    assert P.cmd_status(2).hex() == "0f5502" + "00" * 16 + "66"
    assert P.cmd_start(3).hex() == "0f0508" + "00" * 16 + "1c"
    assert P.cmd_stop(0).hex() == "0ffe01" + "00" * 16 + "0e"
    assert P.is_ack(bytes.fromhex("0f1108f0ffff" + "00" * 13 + "16"), P.OP_SET_PROGRAM, 8)


def test_program_frame_layout():
    p = P.Program("NiMH", P.MODE_CHARGE, charge_ma=500, capacity_mah=2600)
    b = P.cmd_set_program(3, p)
    assert len(b) == 40 and b[:5] == bytes([0x0F, 0x11, 8, 3, 0])
    u = lambda i: int.from_bytes(b[i:i + 2], "big")
    # the NiMH values a real charger was observed to accept
    assert (u(5), u(7), u(11), u(13), u(15), u(24)) == (2600, 500, 1650, 1000, 50, 1000)
    assert b[22] == 3 and b[26] == 45 and b[39] == sum(b[:39]) & 0xFF
    assert P.cmd_set_program(0, p, fahrenheit=True)[26] == 113


def test_status_roundtrip():
    body = bytes([1, 6, 0, 0, 1]) + b"".join(v.to_bytes(2, "big") for v in (65, 1452, 1001, 18)) + bytes([27, 0, 31, 0])
    st = P.parse_status(P.frame(P.OP_STATUS, body))
    assert (st.slot, st.chemistry, st.status_name, st.mv, st.ma, st.mah, st.temp, st.ir_mohm) == \
        (1, "Eneloop", "Charging", 1452, 1001, 18, 27, 31)
    with pytest.raises(ValueError):
        P.parse_status(P.frame(P.OP_STATUS, body)[:-1] + b"\0")


@pytest.mark.parametrize("kw", [
    dict(chemistry="LiIon", mode=0, target_mv=4300),
    dict(chemistry="NiMH", mode=0, target_mv=4200),
    dict(chemistry="LiIon", mode=0, charge_ma=3500),
    dict(chemistry="LiIon", mode=3, discharge_ma=2500),
    dict(chemistry="LiIon", mode=3, cut_mv=2000),
    dict(chemistry="NiZn", mode=2),
    dict(chemistry="Eneloop", mode=2, capacity_mah=0),
])
def test_unsafe_programs_rejected(kw):
    with pytest.raises(P.ProgramError):
        P.cmd_set_program(0, P.Program(**kw))


def test_chemistry_plausibility():
    li, ni = P.Program("LiIon", 0), P.Program("NiMH", 0)
    li.check_resting_voltage(3700)
    ni.check_resting_voltage(1250)
    for prog, mv in ((ni, 3700), (li, 1250), (li, 0)):
        with pytest.raises(P.ProgramError):
            prog.check_resting_voltage(mv)


def test_all_builtin_presets_encode():
    for p in BUILTIN:
        assert len(P.cmd_set_program(0, p["program"])) == 40 and p["program"].describe()


def run(coro):
    return asyncio.run(coro)


async def make(**kw):
    ch = Charger(SimLink(speed=3000, **kw))
    ch.VERIFY_SECONDS = 4
    await ch.connect()
    return ch


def test_start_verified_and_logged(tmp_path):
    async def go():
        ch = await make()
        assert ch.firmware == "1.27"
        mon = Monitor(ch, Store(str(tmp_path / "t.db")), poll=0.05, sample=0)
        prog = P.Program("Eneloop", P.MODE_REFRESH, charge_ma=1000, discharge_ma=500)
        st = await ch.start(0, prog)
        assert st.chemistry == "Eneloop" and st.mode == P.MODE_REFRESH
        mon.begin(0, st, preset_name="x", program=prog.to_dict(), description=prog.describe())
        task = asyncio.create_task(mon.loop())
        for _ in range(400):
            await asyncio.sleep(0.05)
            if mon.runs[0] is None:
                break
        task.cancel()
        r = mon.store.runs()[0]
        assert r["result"] == "Finished" and r["source"] == "app"
        assert 1700 < r["discharged_mah"] < 2000 and r["charged_mah"] > 1500
        assert len(mon.store.run(r["id"])["samples"]) > 10
        # the other slots were never started
        assert (await ch.status(1)).status == P.ST_STANDBY and (await ch.status(2)).status == P.ST_STANDBY
    run(go())


def test_wrong_chemistry_and_empty_slot_refused():
    async def go():
        ch = await make()
        with pytest.raises(P.ProgramError, match="too high"):
            await ch.start(2, P.Program("NiMH", 0))       # Li-ion cell in slot 3
        with pytest.raises(P.ProgramError, match="too low"):
            await ch.start(0, P.Program("LiIon", 0))      # NiMH cell in slot 1
        with pytest.raises(P.ProgramError, match="no battery"):
            await ch.start(3, P.Program("LiIon", 0))
        for s in range(4):
            assert (await ch.status(s)).status == P.ST_STANDBY
    run(go())


def test_ignored_program_write_never_starts():
    async def go():
        ch = await make(firmware=(1, 13), ack_programs=False)
        with pytest.raises(ChargerError, match="did not acknowledge"):
            await ch.start(2, P.Program("LiIon", 0, charge_ma=500))
        assert (await ch.status(2)).status == P.ST_STANDBY
        # even when forced, a charger running a different program gets stopped
        ch.allow_unacked_writes = True
        with pytest.raises(ChargerError, match="was stopped"):
            await ch.start(2, P.Program("LiIon", P.MODE_DISCHARGE, discharge_ma=500))
        assert (await ch.status(2)).status == P.ST_STANDBY
    run(go())


def test_running_slot_not_overwritten():
    async def go():
        ch = await make()
        await ch.start(2, P.Program("LiIon", 0, charge_ma=500))
        with pytest.raises(ChargerError, match="stop it first"):
            await ch.start(2, P.Program("LiIon", 0, charge_ma=2000))
        await ch.stop(2)
        assert (await ch.status(2)).status == P.ST_STANDBY
    run(go())


def test_presets_grouped_by_size_and_kind():
    from mc3000.presets import SIZE_IDS, kind_of
    for size in SIZE_IDS:
        labels = [p["label"] for p in BUILTIN if p["size"] == size and kind_of(p["program"]) == "charge"]
        if size == "LIR2032":       # 50 mA, the charger's minimum, is the only sane speed for a 40 mAh cell
            assert all(p["program"].max_current_ma() == 50 for p in BUILTIN if p["size"] == size)
        else:
            assert [l.split(" · ")[0] for l in labels][:3] == ["Dangerously fast", "Normal", "Max capacity"]
        assert any(kind_of(p["program"]) == "test" for p in BUILTIN if p["size"] == size)
    storage = next(p for p in BUILTIN if p["id"] == "18650-storage")
    assert kind_of(storage["program"]) == "charge"          # Li storage is a way to leave a cell, not a test
    assert kind_of(next(p for p in BUILTIN if p["id"] == "aa-breakin")["program"]) == "test"


def test_end_state():
    from mc3000.app import end_state
    assert end_state(True, "Storage", P.ST_CHARGE) == "storage"
    assert end_state(True, "Refresh", P.ST_CHARGE) == "charged"
    assert end_state(True, "Discharge", P.ST_DISCHARGE) == "discharged"
    assert end_state(False, "Charge", P.ST_CHARGE) == "partial"


def test_cell_last_state_and_last_test(tmp_path):
    from mc3000.store import Store
    s = Store(str(tmp_path / "t.db"))
    cid = s.save_cell(None, "AA Red 1", "AA", "Red", 1, "NiMH", 2000, "", None)
    r1 = s.begin_run(0, "app", cell_id=cid, mode_name="Refresh")
    s.end_run(r1, result="Finished", discharged_mah=1850, ir_mohm=30, end_state="charged")
    r2 = s.begin_run(0, "app", cell_id=cid, mode_name="Charge")
    s.end_run(r2, result="Stopped", end_state="partial")
    c = s.cells()[0]
    assert (c["size"], c["color"], c["number"], c["run_count"]) == ("AA", "Red", "1", 2)
    assert c["last_end_state"] == "partial"                 # most recent run
    assert (c["test_mah"], c["test_ir"]) == (1850, 30)      # most recent completed capacity test


def test_tune_fits_program_to_cell():
    from mc3000.presets import tune
    by_id = {p["id"]: p["program"] for p in BUILTIN}
    p, note = tune(by_id["aa-normal"], 1900)                 # standard Eneloop: tighter backstop
    assert p.capacity_mah == 2550 and "2550" in note and p.charge_ma == 1000
    assert tune(by_id["aa-normal"], None) == (by_id["aa-normal"], None)
    small = P.Program(chemistry="NiMH", mode=P.MODE_CHARGE, capacity_mah=500)
    assert tune(small, 1900) == (small, None)                # never loosens a deliberate limit
    b, _ = tune(by_id["aa-breakin"], 2500)                   # Eneloop Pro break-in
    assert (b.capacity_mah, b.charge_ma, b.discharge_ma) == (2500, 250, 500)
    li, _ = tune(by_id["18650-normal"], 3000)
    assert li.capacity_mah == 4050 and li.end_ma == 75
    coin, _ = tune(by_id["lir2032-charge"], 40)
    assert coin.capacity_mah == 55 and coin.charge_ma == 50


def test_usb_frames_match_the_real_charger():
    by_id = {p["id"]: p["program"] for p in BUILTIN}
    assert P.usb_cmd_status(2)[:8].hex() == "0f0455000257ffff"          # as sent to the charger
    assert P.usb_cmd_start(1)[:7].hex() == "0f03050207ffff"
    assert P.usb_cmd_stop(1)[:7].hex() == "0f03fe0200ffff"
    assert len(P.usb_cmd_set_program(0, by_id["aaa-max"])) == 64
    # what the charger reported back after this program was written to it
    stored = bytes.fromhex("5f00000300051400c801f403e80672003201f40100010300") + bytes([0x03, 0xE8, 45, 0x01, 0xE0, 0, 0, 0])
    want, got = P.program_fields(by_id["aaa-max"]), P.usb_parse_program(stored)
    assert all(got[k] == want[k] for k in want), {k: (want[k], got[k]) for k in want if got[k] != want[k]}
    frame = P.usb_cmd_set_program(2, by_id["18650-normal"])
    assert frame[1] == 32 and frame[2:5] == bytes([0x11, 0, 2]) and frame[33] == sum(frame[2:33]) & 0xFF
    assert frame[13:15] == (2500).to_bytes(2, "big") or frame[15:17] == (4200).to_bytes(2, "big")
    st = P.usb_parse_status(bytes.fromhex("5503060000010b2a057001f40178011300550127021302ca07058348") + bytes(36))
    assert (st.slot, st.chemistry, st.status, st.seconds, st.mv, st.ma, st.mah, st.temp, st.ir_mohm) == \
        (3, "Eneloop", P.ST_CHARGE, 2858, 1392, 500, 376, 28, 85)
    info = P.usb_parse_system(bytes.fromhex("5a0000000000000100010001000001f83030303030300100000000011b1600a1"))
    assert info == {"fahrenheit": False, "firmware": "1.27"}


class FakeHid:
    """A USB charger that behaves like the patched (or stock) firmware."""

    def __init__(self, patched=True):
        self.patched, self.connected = patched, False
        self.mv = [1290, 1300, 0, 0]
        self.active = [False] * 4
        self.prog = [bytes(64)] * 4

    async def connect(self): self.connected = True
    async def close(self): self.connected = False

    def _do(self, report):
        op = report[2]
        if op == P.OP_USB_SYSTEM:
            return bytes.fromhex("5a0000000000000100010001000001f83030303030300100000000011b1600a1")
        if op == P.OP_STATUS:
            s = report[4]
            p = self.prog[s]
            b = bytearray(64)
            b[0], b[1], b[2], b[3], b[5] = 0x55, s, p[5], p[8], 1 if self.active[s] else 0
            b[8:10] = self.mv[s].to_bytes(2, "big")
            b[10:12] = (int.from_bytes(p[9:11], "big") if self.active[s] else 0).to_bytes(2, "big")
            b[14:16] = (250).to_bytes(2, "big")
            return bytes(b)
        if op == P.OP_SET_PROGRAM:
            self.prog[report[4]] = report
        if op == P.OP_USB_GET_PROGRAM:
            p, b = self.prog[report[4]], bytearray(64)
            b[0], b[1], b[3], b[4] = 0x5F, report[4], p[5], p[8]
            b[5:7], b[7:11], b[11:19] = p[6:8], p[9:13], p[13:21]
            b[19], b[20], b[21], b[22], b[23] = p[21], p[22], p[24], p[25], p[26]
            b[24:26], b[26], b[27:29], b[31] = p[31:33], p[28], p[29:31], p[23]
            return bytes(b)
        if op in (P.OP_START, P.OP_STOP):
            mask = report[3] if self.patched else 0x0F
            for s in range(4):
                if mask >> s & 1 and self.mv[s] > 100:
                    self.active[s] = op == P.OP_START

    async def request(self, report, match, timeout=1.5):
        r = self._do(report)
        assert r is not None and match(r)
        return r

    async def send(self, report):
        self._do(report)


def test_usb_charger_starts_and_stops_one_slot():
    from mc3000.charger import UsbCharger
    prog = next(p["program"] for p in BUILTIN if p["id"] == "aa-normal")

    async def go():
        hid = FakeHid()
        ch = UsbCharger(hid)
        await ch.connect()
        assert ch.firmware == "1.27"
        st = await ch.start(0, prog)
        assert st.active and st.ma == 1000 and hid.active == [True, False, False, False]
        await ch.stop(0)
        assert hid.active == [False] * 4

        stock = FakeHid(patched=False)          # stock firmware starts every slot: must be caught and stopped
        ch = UsbCharger(stock)
        await ch.connect()
        with pytest.raises(ChargerError, match="patched firmware"):
            await ch.start(0, prog)
        assert stock.active == [False] * 4
    asyncio.run(go())


def test_usb_status_reports_an_empty_slot_as_zero_volts():
    idle = bytearray(64)
    idle[0], idle[1], idle[8:10] = 0x55, 2, (1022).to_bytes(2, "big")
    assert P.usb_parse_status(bytes(idle)).mv == 1022          # stock firmware: no flag, voltage as measured
    idle[28] = 2
    assert P.usb_parse_status(bytes(idle)).mv == 1022          # cell present
    idle[28] = 1
    assert P.usb_parse_status(bytes(idle)).mv == 0             # empty slot floating at 1 V
    idle[5] = 1
    assert P.usb_parse_status(bytes(idle)).mv == 1022          # never hide the voltage of a running slot


def test_tune_exact_capacity_can_raise_the_cutoff():
    from mc3000.presets import tune
    aa = next(p["program"] for p in BUILTIN if p["id"] == "aa-normal")       # generic cut-off 3400 mAh
    assert tune(aa, 2800)[0].capacity_mah == 3400                            # a tracked cell never loosens it
    p, note = tune(aa, 2800, exact=True)                                     # typed in for this start: 135 %
    assert p.capacity_mah == 3800 and "entered" in note
    assert tune(aa, 1900, exact=True)[0].capacity_mah == 2550


def test_cell_marking_is_free_text(tmp_path):
    # Cells are often marked with the year they were bought ("2025-1"); only numbers used to be accepted.
    from aiohttp import web
    from mc3000.app import Api, COLOR_NAMES, SIZE_IDS

    class Req:
        def __init__(self, body):
            self.body = body

        async def json(self):
            return self.body

    api = Api.__new__(Api)
    api.store = Store(str(tmp_path / "t.db"))
    size, color = sorted(SIZE_IDS)[0], sorted(COLOR_NAMES)[0]
    for mark in ("2025-10", "007", "2025-2", "20251", 3):
        asyncio.run(api.save_cell(Req({"size": size, "color": color, "number": mark})))
    assert [c["number"] for c in api.store.cells()] == ["3", "007", "2025-2", "2025-10", "20251"]   # kept as typed, sorted naturally
    with pytest.raises(web.HTTPBadRequest) as e:                 # the same marking twice
        asyncio.run(api.save_cell(Req({"size": size, "color": color, "number": "2025-2"})))
    assert "already exists" in e.value.text
    with pytest.raises(web.HTTPBadRequest) as e:
        asyncio.run(api.save_cell(Req({"size": size, "color": color, "number": " "})))
    assert "marking" in e.value.text


def test_old_numbered_cells_keep_their_number(tmp_path):
    path = str(tmp_path / "t.db")
    s = Store(path)
    s.db.execute("INSERT INTO cells (label, size, color, number, chemistry, created) VALUES ('AA Red 4', 'AA', 'Red', 4, 'NiMH', 0)")
    s.db.execute("UPDATE cells SET mark = NULL")
    s.db.commit()
    assert [c["number"] for c in Store(path).cells()] == ["4"]
