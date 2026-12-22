"""Local web app: polls the charger, logs every run, serves the UI and JSON API."""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import logging
import pathlib
import re
import sqlite3
import time
from dataclasses import asdict

from aiohttp import web

from . import protocol as P
from .charger import BleLink, Charger, ChargerError, SimLink, UsbCharger, UsbHid
from .presets import BUILTIN, COLOR_NAMES, COLORS, MODELS, SIZE_IDS, SIZES, kind_of, tune
from .store import Store

log = logging.getLogger("mc3000")
WEB = pathlib.Path(__file__).parent / "web"


def end_state(finished: bool, mode_name: str | None, last_phase: int | None) -> str:
    """What a run left the cell as: 'storage', 'charged', 'discharged' or 'partial'."""
    if not finished:
        return "partial"
    if mode_name == "Storage":
        return "storage"
    return "discharged" if last_phase == P.ST_DISCHARGE else "charged"


class Monitor:
    def __init__(self, charger: Charger, store: Store, poll: float = 2.0, sample: float = 5.0):
        self.charger, self.store, self.poll, self.sample = charger, store, poll, sample
        self.status: list[P.SlotStatus | None] = [None] * P.SLOTS
        self.runs: list[dict | None] = [None] * P.SLOTS
        self.starting: set[int] = set()
        self.error: str | None = "connecting..."

    async def loop(self) -> None:
        delay = 1
        while True:
            try:
                if not self.charger.link.connected:
                    await self.charger.connect()
                for slot in range(P.SLOTS):
                    st = await self.charger.status(slot)
                    self.status[slot] = st
                    if slot not in self.starting:
                        self.track(slot, st)
                self.error, delay = None, 1
                await asyncio.sleep(self.poll)
            except (ChargerError, ValueError) as e:
                self.error = str(e)
                log.warning("charger: %s", e)
                await self.charger.link.close()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15)

    def begin(self, slot: int, st: P.SlotStatus, **meta) -> None:
        source = "app" if meta else "charger"
        meta.setdefault("description", f"{st.chemistry} · {st.mode_name} (started on the charger)")
        run_id = self.store.begin_run(slot, source, chemistry=st.chemistry, mode_name=st.mode_name, **meta)
        self.runs[slot] = dict(id=run_id, t0=time.monotonic(), last=-1e9, phase=None, charged=None,
                               discharged=None, ir=None, max_temp=0, description=meta["description"],
                               mode_name=st.mode_name, last_phase=None,
                               preset_name=meta.get("preset_name"), cell_id=meta.get("cell_id"))
        self.track(slot, st)

    def track(self, slot: int, st: P.SlotStatus) -> None:
        run = self.runs[slot]
        if run is None:
            if st.active:
                self.begin(slot, st)
            return
        t = time.monotonic() - run["t0"]
        changed = st.status != run["phase"]
        if changed or t - run["last"] >= self.sample or not st.active:
            self.store.add_sample(run["id"], t, st)
            run["last"] = t
        if changed:
            run["phase"] = st.status
            if st.status == P.ST_CHARGE:
                run["charged"] = 0
            elif st.status == P.ST_DISCHARGE:
                run["discharged"] = 0
        if st.status in (P.ST_CHARGE, P.ST_DISCHARGE):
            run["last_phase"] = st.status
        if st.status == P.ST_CHARGE:
            run["charged"] = max(run["charged"], st.mah)
        elif st.status == P.ST_DISCHARGE:
            run["discharged"] = max(run["discharged"], st.mah)
        run["max_temp"] = max(run["max_temp"], st.temp)
        if st.ir_mohm:
            run["ir"] = st.ir_mohm
        if not st.active:
            result = "Stopped" if st.status == P.ST_STANDBY else st.status_name
            self.store.end_run(run["id"], result=result, charged_mah=run["charged"],
                               discharged_mah=run["discharged"], end_mv=st.mv, ir_mohm=run["ir"],
                               max_temp=run["max_temp"], seconds=round(t),
                               end_state=end_state(st.status == P.ST_DONE, run["mode_name"], run["last_phase"]))
            self.runs[slot] = None


class Api:
    def __init__(self, monitor: Monitor):
        self.m, self.store, self.charger = monitor, monitor.store, monitor.charger

    # ---- presets
    def presets(self) -> list[dict]:
        out = [dict(p) for p in BUILTIN]
        for c in self.store.custom_presets():
            try:
                prog = P.Program.from_dict(c["program"])
                prog.validate()
            except P.ProgramError as e:
                log.warning("custom preset %s ignored: %s", c["id"], e)
                continue
            out.append({"id": c["id"], "name": c["name"], "label": c["name"], "builtin": False,
                        "size": c["size"] if c["size"] in SIZE_IDS else None, "program": prog})
        return out

    def preset(self, pid: str) -> dict:
        for p in self.presets():
            if p["id"] == pid:
                return p
        raise web.HTTPBadRequest(text=f"unknown preset {pid!r}")

    @staticmethod
    def _preset_json(p: dict) -> dict:
        return {"id": p["id"], "name": p["name"], "label": p["label"], "size": p["size"],
                "kind": kind_of(p["program"]), "builtin": p["builtin"],
                "program": p["program"].to_dict(), "description": p["program"].describe()}

    async def meta(self, _r):
        return web.json_response({"sizes": SIZES, "colors": [{"name": n, "hex": h} for n, h in COLORS],
                                  "models": {s: [{"name": n, "mah": m} for n, m in v] for s, v in MODELS.items()}})

    def planned(self, preset_id, cell_id, capacity=None) -> tuple[dict, P.Program, str | None]:
        """The exact program a start would run: the preset, fitted to the capacity typed in
        for this start, else to the tracked cell's nominal capacity, if any."""
        try:
            capacity = int(capacity) if capacity not in (None, "") else None
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="capacity must be a number of mAh")
        if capacity is not None and not 10 <= capacity <= 30000:
            raise web.HTTPBadRequest(text="capacity must be 10-30000 mAh")
        preset = self.preset(preset_id)
        cell = self.store.cell(cell_id) if cell_id else None
        if cell and cell["size"] and preset.get("size") and cell["size"] != preset["size"]:
            raise web.HTTPBadRequest(text=f"{preset['name']} is a program for {preset['size']} cells, "
                                          f"but {cell['label']} is tracked as {cell['size']}")
        try:
            if capacity:
                prog, note = tune(preset["program"], capacity, exact=True)
            else:
                prog, note = tune(preset["program"], cell["nominal_mah"] if cell else None)
        except P.ProgramError as e:
            raise web.HTTPBadRequest(text=f"cannot fit {preset['name']} to this cell: {e}")
        return preset, prog, note

    async def plan(self, r):
        out = []
        for item in (await r.json()).get("items", []):
            _preset, prog, note = self.planned(item.get("preset_id"), item.get("cell_id") or None, item.get("capacity"))
            out.append({"program": prog.to_dict(), "description": prog.describe(), "note": note})
        return web.json_response(out)

    async def get_presets(self, _r):
        return web.json_response([self._preset_json(p) for p in self.presets()])

    @staticmethod
    def _program(body) -> P.Program:
        try:
            prog = P.Program.from_dict(body)
            prog.validate()
            return prog
        except (P.ProgramError, TypeError) as e:
            raise web.HTTPBadRequest(text=str(e))

    async def preview(self, r):
        prog = self._program(await r.json())
        return web.json_response({"program": prog.to_dict(), "description": prog.describe()})

    async def save_preset(self, r):
        body = await r.json()
        name = str(body.get("name", "")).strip()
        if not name:
            raise web.HTTPBadRequest(text="preset needs a name")
        prog = self._program(body.get("program") or {})
        pid = body.get("id") or "custom-" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        if any(p["id"] == pid for p in BUILTIN):
            raise web.HTTPBadRequest(text="built-in presets cannot be overwritten; save under a new name")
        size = body.get("size") if body.get("size") in SIZE_IDS else None
        self.store.save_preset(pid, name, prog.to_dict(), size)
        return web.json_response({"id": pid})

    async def delete_preset(self, r):
        self.store.delete_preset(r.match_info["id"])
        return web.json_response({})

    # ---- live state
    async def state(self, _r):
        last = self.store.get("last_preset", {})
        slots = []
        for i in range(P.SLOTS):
            st, run = self.m.status[i], self.m.runs[i]
            slots.append({"slot": i, "status": asdict(st) | {"active": st.active, "error": st.error} if st else None,
                          "run": {k: run[k] for k in ("id", "description", "preset_name", "cell_id")} if run else None,
                          "starting": i in self.m.starting, "last_preset": last.get(str(i)),
                          "plot_run": run["id"] if run else self.store.last_run_id(i)})
        return web.json_response({"connected": self.charger.link.connected and not self.m.error,
                                  "error": self.m.error, "firmware": self.charger.firmware, "slots": slots})

    async def start(self, r):
        body = await r.json()
        if body.get("confirmed") is not True:
            raise web.HTTPBadRequest(text="start must be confirmed")
        plans = []
        for item in body.get("starts", []):
            slot = item.get("slot")
            if slot not in range(P.SLOTS) or slot in self.m.starting or any(slot == p[0] for p in plans):
                raise web.HTTPBadRequest(text=f"bad or busy slot {slot!r}")
            cell_id = item.get("cell_id") or None
            plans.append((slot, *self.planned(item.get("preset_id"), cell_id, item.get("capacity"))[:2], cell_id))
        if not plans:
            raise web.HTTPBadRequest(text="nothing to start")
        results = []
        for slot, preset, prog, cell_id in plans:
            self.m.starting.add(slot)
            try:
                st = await self.charger.start(slot, prog)
                self.m.status[slot] = st
                self.m.begin(slot, st, cell_id=cell_id, preset_name=preset["name"],
                             program=prog.to_dict(), description=prog.describe())
                last = self.store.get("last_preset", {})
                last[str(slot)] = preset["id"]
                self.store.put("last_preset", last)
                results.append({"slot": slot, "ok": True})
            except (ChargerError, P.ProgramError) as e:
                results.append({"slot": slot, "ok": False, "error": str(e)})
            finally:
                self.m.starting.discard(slot)
        return web.json_response({"results": results})

    async def stop(self, r):
        slot = (await r.json()).get("slot")
        if slot not in range(P.SLOTS):
            raise web.HTTPBadRequest(text="bad slot")
        try:
            await self.charger.stop(slot)
        except ChargerError as e:
            raise web.HTTPBadGateway(text=str(e))
        return web.json_response({})

    # ---- history
    async def get_runs(self, r):
        cell = r.query.get("cell_id")
        return web.json_response(self.store.runs(int(cell) if cell else None))

    def _run(self, r) -> dict:
        run = self.store.run(int(r.match_info["id"]))
        if not run:
            raise web.HTTPNotFound()
        return run

    async def get_run(self, r):
        return web.json_response(self._run(r))

    async def run_csv(self, r):
        run = self._run(r)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["seconds", "status", "mV", "mA", "mAh", "temp_C"])
        w.writerows(run["samples"])
        return web.Response(text=buf.getvalue(), content_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="mc3000-run-{run["id"]}.csv"'})

    async def patch_run(self, r):
        run = self._run(r)
        cell_id = (await r.json()).get("cell_id") or None
        self.store.set_run_cell(run["id"], cell_id)
        for live in self.m.runs:
            if live and live["id"] == run["id"]:
                live["cell_id"] = cell_id
        return web.json_response({})

    async def delete_run(self, r):
        run_id = int(r.match_info["id"])
        if any(live and live["id"] == run_id for live in self.m.runs):
            raise web.HTTPBadRequest(text="this run is still in progress")
        self.store.delete_run(run_id)
        return web.json_response({})

    async def get_cells(self, _r):
        cells = self.store.cells()
        for c in cells:
            if c["last_run"] is None:
                c["state"] = None
            elif c["last_ended"] is None:
                c["state"] = "running"
            else:      # runs logged before end_state existed: best guess from mode and result
                c["state"] = c["last_end_state"] or end_state(
                    c["last_result"] == "Finished", c["last_mode"],
                    P.ST_DISCHARGE if c["last_mode"] == "Discharge" else P.ST_CHARGE)
        return web.json_response(cells)

    async def save_cell(self, r):
        b = await r.json()
        size, color = b.get("size"), b.get("color")
        number = " ".join(str(b.get("number") or "").split())      # any text: "7", "2025-1", "A12"
        if size not in SIZE_IDS or color not in COLOR_NAMES:
            raise web.HTTPBadRequest(text="a cell needs a type and a colour")
        if not number or len(number) > 20 or not number.isprintable():
            raise web.HTTPBadRequest(text="the marking is what you write on the cell: 1 to 20 characters")
        chemistry = next(s["chemistry"] for s in SIZES if s["id"] == size)
        try:
            cid = self.store.save_cell(b.get("id"), f"{size} {color} {number}", size, color, number, chemistry,
                                       int(b["nominal_mah"]) if b.get("nominal_mah") else None,
                                       b.get("notes") or "", b.get("preset_id") or None,
                                       str(b.get("model") or "")[:60] or None)
        except sqlite3.IntegrityError:
            raise web.HTTPBadRequest(text=f"{size} {color} #{number} already exists")
        except Exception as e:
            raise web.HTTPBadRequest(text=f"could not save cell: {e}")
        return web.json_response({"id": cid})

    async def delete_cell(self, r):
        self.store.delete_cell(int(r.match_info["id"]))
        return web.json_response({})


def build(monitor: Monitor) -> web.Application:
    api = Api(monitor)
    app = web.Application()
    app.add_routes([
        web.get("/", lambda _r: web.FileResponse(WEB / "index.html")),
        web.get("/api/state", api.state),
        web.get("/api/meta", api.meta),
        web.get("/api/presets", api.get_presets),
        web.post("/api/presets", api.save_preset),
        web.delete("/api/presets/{id}", api.delete_preset),
        web.post("/api/preview", api.preview),
        web.post("/api/plan", api.plan),
        web.post("/api/start", api.start),
        web.post("/api/stop", api.stop),
        web.get("/api/runs", api.get_runs),
        web.get(r"/api/runs/{id:\d+}.csv", api.run_csv),
        web.get(r"/api/runs/{id:\d+}", api.get_run),
        web.patch(r"/api/runs/{id:\d+}", api.patch_run),
        web.delete(r"/api/runs/{id:\d+}", api.delete_run),
        web.get("/api/cells", api.get_cells),
        web.post("/api/cells", api.save_cell),
        web.delete(r"/api/cells/{id:\d+}", api.delete_cell),
    ])

    async def background(app):
        task = asyncio.create_task(monitor.loop())
        yield
        task.cancel()
        await monitor.charger.link.close()

    app.cleanup_ctx.append(background)
    return app


def main() -> None:
    ap = argparse.ArgumentParser(prog="mc3000", description="A better front end for the SkyRC MC3000 charger")
    ap.add_argument("--sim", action="store_true", help="use a simulated charger (no hardware needed)")
    ap.add_argument("--address", help="Bluetooth address of the charger (default: scan)")
    ap.add_argument("--usb", action="store_true",
                    help="talk to the charger over its USB cable, not Bluetooth (needs the patched firmware)")
    ap.add_argument("--usb-device", help="hidraw device of the charger, e.g. /dev/hidraw3 (default: find it)")
    ap.add_argument("--host", default="127.0.0.1", help="bind address; 0.0.0.0 to reach it from a phone (no login!)")
    ap.add_argument("--port", type=int, default=8300)
    ap.add_argument("--db", default=str(pathlib.Path.home() / ".local/share/mc3000/mc3000.db"))
    ap.add_argument("--allow-unacked-writes", action="store_true",
                    help="start even if the charger does not acknowledge the program (start is still verified)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if args.sim and args.db == ap.get_default("db"):
        args.db = args.db.replace("mc3000.db", "sim.db")
    pathlib.Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    if args.usb or args.usb_device:
        charger = UsbCharger(UsbHid(args.usb_device))
    else:
        charger = Charger(SimLink() if args.sim else BleLink(args.address), args.allow_unacked_writes)
    monitor = Monitor(charger, Store(args.db))
    web.run_app(build(monitor), host=args.host, port=args.port, print=lambda *_: log.info(
        "open http://%s:%d", args.host, args.port))


if __name__ == "__main__":
    main()
