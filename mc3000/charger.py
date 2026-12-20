"""Talking to the charger: BLE link, USB link, a simulated link, and the safe start sequence."""

from __future__ import annotations

import asyncio
import errno
import glob
import logging
import os
import select
import random
import time

from . import protocol as P

log = logging.getLogger("mc3000")


class ChargerError(Exception):
    pass


class Link:
    """Request/response over one write+notify characteristic."""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._waiter: tuple | None = None

    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def _write(self, data: bytes) -> None: ...

    @property
    def connected(self) -> bool:
        return False

    def _on_notify(self, data: bytes) -> None:
        data = bytes(data)
        if self._waiter and not self._waiter[1].done() and self._waiter[0](data):
            self._waiter[1].set_result(data)

    async def request(self, chunks: list[bytes], match, timeout: float = 2.0) -> bytes:
        async with self._lock:
            fut = asyncio.get_running_loop().create_future()
            self._waiter = (match, fut)
            try:
                for i, chunk in enumerate(chunks):
                    if i:
                        await asyncio.sleep(0.05)
                    await self._write(chunk)
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                raise ChargerError("charger did not answer") from None
            finally:
                self._waiter = None


class BleLink(Link):
    def __init__(self, address: str | None = None):
        super().__init__()
        self.address = address
        self._client = None

    @property
    def connected(self) -> bool:
        return bool(self._client and self._client.is_connected)

    async def connect(self) -> None:
        from bleak import BleakClient, BleakScanner
        target = self.address
        if not target:
            log.info("scanning for the charger...")
            target = await BleakScanner.find_device_by_filter(
                lambda d, adv: (d.name in P.BLE_NAMES or adv.local_name in P.BLE_NAMES
                                or P.SERVICE_UUID in (adv.service_uuids or [])), timeout=10)
            if not target:
                raise ChargerError("no MC3000 found over Bluetooth (is the phone app still connected to it?)")
        self._client = BleakClient(target)
        try:
            await self._client.connect()
            await self._client.start_notify(P.CHAR_UUID, lambda _c, data: self._on_notify(data))
        except Exception as e:
            self._client = None
            raise ChargerError(f"Bluetooth connect failed: {e}") from None
        log.info("connected to %s", getattr(target, "address", target))

    async def close(self) -> None:
        if self._client:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None

    async def _write(self, data: bytes) -> None:
        if not self.connected:
            raise ChargerError("not connected")
        try:
            await self._client.write_gatt_char(P.CHAR_UUID, data)
        except Exception as e:
            raise ChargerError(f"Bluetooth write failed: {e}") from None


class Charger:
    """High-level operations. `start()` is the only way a slot gets started."""

    VERIFY_SECONDS = 12

    def __init__(self, link: Link, allow_unacked_writes: bool = False):
        self.link = link
        self.allow_unacked_writes = allow_unacked_writes
        self.firmware: str | None = None
        self.fahrenheit = False

    async def connect(self) -> None:
        await self.link.connect()
        try:
            self.firmware = P.parse_version(await self.link.request(
                [P.cmd_version()], lambda d: len(d) > 1 and d[1] == P.OP_VERSION))
        except (ChargerError, ValueError):
            self.firmware = None
        # Firmware 1.14 does not answer the settings query. Assume Celsius then:
        # if the charger is really set to Fahrenheit, a 45 "degree" cut-off only
        # stops a run early, never late.
        try:
            basic = P.parse_basic(await self.link.request(
                [P.cmd_basic()], lambda d: len(d) > 1 and d[1] == P.OP_BASIC))
            self.fahrenheit = basic["fahrenheit"]
        except (ChargerError, ValueError):
            log.warning("charger did not report its settings; assuming Celsius")
            self.fahrenheit = False

    async def status(self, slot: int) -> P.SlotStatus:
        data = await self.link.request(
            [P.cmd_status(slot)], lambda d: len(d) == P.FRAME_LEN and d[1] == P.OP_STATUS and d[2] == slot)
        st = P.parse_status(data)
        if self.fahrenheit:
            st.temp = round((st.temp - 32) * 5 / 9)
        return st

    async def stop(self, slot: int) -> None:
        mask = 1 << slot
        await self.link.request([P.cmd_stop(slot)], lambda d: P.is_ack(d, P.OP_STOP, mask))

    async def _send_program(self, slot: int, program: P.Program) -> None:
        mask = 1 << slot
        data = P.cmd_set_program(slot, program, self.fahrenheit)
        try:
            await self.link.request([data[:20], data[20:]], lambda d: P.is_ack(d, P.OP_SET_PROGRAM, mask))
        except ChargerError:
            if not self.allow_unacked_writes:
                raise ChargerError(
                    f"the charger did not acknowledge the program (firmware {self.firmware or 'unknown'}; "
                    "firmware older than 1.27 is known to ignore programs sent over Bluetooth). Nothing was started."
                ) from None
            log.warning("program write not acknowledged; continuing because --allow-unacked-writes is set")

    async def _send_start(self, slot: int) -> None:
        await self.link.request([P.cmd_start(slot)], lambda d: P.is_ack(d, P.OP_START, 1 << slot))

    async def start(self, slot: int, program: P.Program) -> P.SlotStatus:
        """Write `program` to `slot`, start it, and confirm the charger is really
        running that program. On any doubt the slot is stopped and an error raised."""
        program.validate()
        st = await self.status(slot)
        if st.active:
            raise ChargerError(f"slot {slot + 1} is running; stop it first")
        program.check_resting_voltage(st.mv)

        # Clear finished/error state so the write and start are accepted.
        if st.status != P.ST_STANDBY:
            await self.stop(slot)
            await asyncio.sleep(0.3)

        await self._send_program(slot, program)
        await self._send_start(slot)

        # Verify: the charger reports chemistry/mode only once running. If it is
        # running anything other than what was asked, stop immediately.
        limit = program.max_current_ma() * 1.15 + 60
        deadline = time.monotonic() + self.VERIFY_SECONDS
        problem = "the slot did not start"
        while time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            st = await self.status(slot)
            if st.error:
                raise ChargerError(f"slot {slot + 1}: {st.status_name}")
            if not st.active and st.status != P.ST_DONE:
                continue
            if st.chem_code != program.chem_code or st.mode != program.mode:
                problem = (f"the charger started {st.chemistry} {st.mode_name} instead of "
                           f"{program.chemistry} {P.mode_name(program.chem_code, program.mode)}")
            elif st.ma > limit:
                problem = f"current {st.ma} mA exceeds the program's {program.max_current_ma()} mA"
            else:
                return st
            break
        try:
            await self.stop(slot)
            stopped = "The slot was stopped."
        except ChargerError:
            stopped = "STOPPING THE SLOT FAILED -- check the charger now."
        raise ChargerError(f"slot {slot + 1}: {problem}. {stopped}")


# ---------------------------------------------------------------- USB

class UsbHid:
    """The charger's USB HID interface (a Linux hidraw device): one request, one reply."""

    HID_ID = "0003:00000000:00000001"

    def __init__(self, path: str | None = None):
        self.path = path
        self._fd: int | None = None
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._fd is not None

    def _find(self) -> str:
        if self.path:
            return self.path
        for d in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
            try:
                if f"HID_ID={self.HID_ID}" in open(d + "/device/uevent").read().upper():
                    return "/dev/" + os.path.basename(d)
            except OSError:
                continue
        raise ChargerError("no MC3000 found on USB (is the cable plugged in and the charger powered?)")

    async def connect(self) -> None:
        path = self._find()
        try:
            self._fd = os.open(path, os.O_RDWR)
        except PermissionError:
            raise ChargerError(f"no permission to open {path}; a udev rule is needed (see README)") from None
        except OSError as e:
            raise ChargerError(f"cannot open {path}: {e}") from None
        log.info("connected to %s", path)

    async def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def _exchange(self, report: bytes, match, timeout: float) -> bytes | None:
        fd = self._fd
        if fd is None:
            raise ChargerError("not connected")
        try:
            while select.select([fd], [], [], 0)[0]:      # drop anything stale
                os.read(fd, 256)
            os.write(fd, b"\0" + report)                   # leading 0 = HID report id
            if match is None:
                return None
            deadline = time.monotonic() + timeout
            while (left := deadline - time.monotonic()) > 0:
                if select.select([fd], [], [], left)[0]:
                    data = os.read(fd, 256)
                    if data and match(data):
                        return data
        except OSError as e:
            try:
                os.close(fd)
            except OSError:
                pass
            self._fd = None
            if e.errno == errno.EPROTO:
                raise ChargerError("the USB link is stale (the charger restarted); "
                                   "unplug and replug the USB cable") from None
            raise ChargerError(f"USB error: {e}") from None
        raise ChargerError("the charger did not answer over USB (it ignores USB while a phone or "
                           "another program is connected to it over Bluetooth)")

    async def request(self, report: bytes, match, timeout: float = 1.5) -> bytes:
        async with self._lock:
            return await asyncio.get_running_loop().run_in_executor(None, self._exchange, report, match, timeout)

    async def send(self, report: bytes) -> None:
        async with self._lock:
            await asyncio.get_running_loop().run_in_executor(None, self._exchange, report, None, 0)


class UsbCharger(Charger):
    """The charger over its USB cable. Needs the patched firmware (firmware/patch/) for
    per-slot start and stop: stock firmware starts and stops every slot at once. The
    charger does not acknowledge USB commands, so every step is confirmed by reading back."""

    def __init__(self, link=None):
        super().__init__(link or UsbHid())

    async def connect(self) -> None:
        await self.link.connect()
        try:
            info = P.usb_parse_system(await self.link.request(
                P.usb_cmd_system(), lambda d: d[0] == P.OP_USB_SYSTEM))
        except (ChargerError, ValueError) as e:
            await self.link.close()
            raise ChargerError(str(e)) from None
        self.firmware, self.fahrenheit = info["firmware"], info["fahrenheit"]

    async def status(self, slot: int) -> P.SlotStatus:
        st = P.usb_parse_status(await self.link.request(
            P.usb_cmd_status(slot), lambda d: d[0] == P.OP_STATUS and d[1] == slot))
        if self.fahrenheit:
            st.temp = round((st.temp - 32) * 5 / 9)
        return st

    async def stop(self, slot: int) -> None:
        await self.link.send(P.usb_cmd_stop(slot))
        for _ in range(8):
            await asyncio.sleep(0.5)
            if not (await self.status(slot)).active:
                return
        raise ChargerError(f"slot {slot + 1} did not stop")

    async def _send_program(self, slot: int, program: P.Program) -> None:
        want = P.program_fields(program, self.fahrenheit)
        await self.link.send(P.usb_cmd_set_program(slot, program, self.fahrenheit))
        await asyncio.sleep(0.3)
        got = P.usb_parse_program(await self.link.request(
            P.usb_cmd_get_program(slot), lambda d: d[0] == P.OP_USB_GET_PROGRAM and d[1] == slot))
        diff = [f"{k}: sent {want[k]}, stored {got[k]}" for k in want if got[k] != want[k]]
        if diff:
            raise ChargerError("the charger did not store the program as sent (" + "; ".join(diff)
                               + "). Nothing was started.")

    async def _send_start(self, slot: int) -> None:
        idle = [s for s in range(P.SLOTS) if s != slot and not (await self.status(s)).active]
        await self.link.send(P.usb_cmd_start(slot))
        await asyncio.sleep(1.5)
        strays = [s for s in idle if (await self.status(s)).active]
        if strays:      # stock firmware ignores the slot mask and starts everything
            for s in strays + [slot]:
                await self.link.send(P.usb_cmd_stop(s))
                await asyncio.sleep(0.3)
            raise ChargerError(
                "the charger also started slot " + ", ".join(str(s + 1) for s in strays)
                + ": its firmware cannot start one slot over USB (the patched firmware is needed). "
                  "A stop was sent to every slot involved -- check the charger.")


# ---------------------------------------------------------------- simulator

class _SimSlot:
    def __init__(self, mv: int, capacity: int, li: bool):
        self.rest_mv, self.capacity, self.li = mv, capacity, li
        self.soc = 0.25 if mv else 0.0
        self.chem, self.mode, self.status = (0 if li else 3), 0, P.ST_STANDBY
        self.program: bytes | None = None
        self.t0 = self.mah = 0.0
        self.phase_ma = 0
        self.phases: list[int] = []

    def volts(self) -> int:
        if not self.rest_mv:
            return 0
        lo, hi = (3300, 4150) if self.li else (1180, 1420)
        v = lo + (hi - lo) * (self.soc ** 0.6)
        if self.status == P.ST_CHARGE:
            v += 60 if self.li else 70
            if not self.li and self.soc > 0.97:
                v -= 8
        elif self.status == P.ST_DISCHARGE:
            v -= 90 if self.li else 110
        return int(v + random.uniform(-1.5, 1.5))


class SimLink(Link):
    """A fake MC3000 speaking the real frames. `speed` compresses time."""

    def __init__(self, speed: float = 120.0, firmware=(1, 27), ack_programs: bool = True):
        super().__init__()
        self.speed, self.firmware, self.ack_programs = speed, firmware, ack_programs
        self.slots = [_SimSlot(1260, 1900, False), _SimSlot(1245, 1900, False),
                      _SimSlot(3650, 3000, True), _SimSlot(0, 0, False)]
        self._up = False
        self._buf = b""
        self._last = time.monotonic()

    @property
    def connected(self) -> bool:
        return self._up

    async def connect(self) -> None:
        self._up = True

    async def close(self) -> None:
        self._up = False

    def _advance(self) -> None:
        now = time.monotonic()
        dt = (now - self._last) * self.speed
        self._last = now
        for s in self.slots:
            if s.status not in (P.ST_CHARGE, P.ST_DISCHARGE):
                continue
            ma = s.phase_ma
            if s.status == P.ST_CHARGE and s.li and s.soc > 0.8:
                ma = max(int(ma * (1 - (s.soc - 0.8) / 0.2)), 40)
            s.now_ma = ma
            d = ma * dt / 3600
            s.mah += d
            s.soc += (d if s.status == P.ST_CHARGE else -d) / s.capacity
            done = s.soc >= 1.0 if s.status == P.ST_CHARGE else s.soc <= 0.02
            if done:
                s.soc = min(max(s.soc, 0.02), 1.0)
                if s.phases:
                    s.status = s.phases.pop(0)
                    s.phase_ma = self._phase_ma(s)
                    s.mah = 0
                else:
                    s.status = P.ST_DONE

    @staticmethod
    def _phase_ma(s: _SimSlot) -> int:
        p = s.program
        return int.from_bytes(p[7:9] if s.status == P.ST_CHARGE else p[9:11], "big")

    async def _write(self, data: bytes) -> None:
        if not self._up:
            raise ChargerError("not connected")
        self._advance()
        if self._buf or (len(data) == 20 and data[1] == P.OP_SET_PROGRAM):
            self._buf += data
            if len(self._buf) < P.PROGRAM_LEN:
                return
            data, self._buf = self._buf, b""
        reply = self._handle(data)
        if reply:
            asyncio.get_running_loop().call_soon(self._on_notify, reply)

    def _handle(self, d: bytes) -> bytes | None:
        if P.checksum(d[:-1]) != d[-1]:
            return None
        op = d[1]
        if op == P.OP_VERSION:
            return bytes([P.MAGIC, op]) + bytes(12) + bytes([*self.firmware, 22, 0, 0, 0x99])
        if op == P.OP_BASIC:
            return P.frame(op, bytes([0, 1, 0, 0, 0]) + (12000).to_bytes(2, "big"))
        if op == P.OP_STATUS:
            s = self.slots[d[2]]
            run = s.status in (P.ST_CHARGE, P.ST_DISCHARGE)
            secs = int((time.monotonic() - s.t0) * self.speed) & 0xFFFF if s.status else 0
            ir = 0 if not s.rest_mv else (45 if s.li else 28)
            body = bytes([d[2], s.chem, s.mode, 0, s.status]) + b"".join(
                v.to_bytes(2, "big") for v in (secs, s.volts(), getattr(s, "now_ma", 0) if run else 0, int(s.mah)))
            body += bytes([24 + (6 if run else 0)]) + ir.to_bytes(2, "big") + b"\0"
            return P.frame(op, body)
        if op == P.OP_SET_PROGRAM:
            if not self.ack_programs:
                return None
            for i, s in enumerate(self.slots):
                if d[2] >> i & 1:
                    s.program = d
            return P.ack(op, d[2])
        if op == P.OP_START:
            for i, s in enumerate(self.slots):
                if d[2] >> i & 1 and s.rest_mv:
                    p = s.program or bytes([0, 0, 0, 0 if s.li else 3, 0, 0, 0, 0, 200, 0, 200]) + bytes(29)
                    s.program = p
                    s.chem, s.mode = p[3], p[4]
                    seq = {0: [1], 1: [1, 2, 1], 2: [1, 2, 1] if s.chem in P.NICKEL else [2 if s.soc > .5 else 1],
                           3: [2], 4: [1, 2, 1]}[s.mode]
                    s.status, s.phases = seq[0], seq[1:]
                    s.phase_ma = s.now_ma = self._phase_ma(s)
                    s.mah, s.t0 = 0, time.monotonic()
            return P.ack(op, d[2])
        if op == P.OP_STOP:
            for i, s in enumerate(self.slots):
                if d[2] >> i & 1:
                    s.status, s.phases = P.ST_STANDBY, []
            return P.ack(op, d[2])
        return None
