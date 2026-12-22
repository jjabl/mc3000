"""SQLite storage: runs with their curves, cells, custom presets, last-used choices."""

from __future__ import annotations

import json
import re
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS cells (
    id INTEGER PRIMARY KEY, label TEXT NOT NULL UNIQUE, chemistry TEXT, nominal_mah INTEGER,
    notes TEXT DEFAULT '', preset_id TEXT, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, slot INTEGER NOT NULL, cell_id INTEGER REFERENCES cells(id) ON DELETE SET NULL,
    started REAL NOT NULL, ended REAL, source TEXT NOT NULL,         -- 'app' or 'charger'
    preset_name TEXT, program TEXT, chemistry TEXT, mode_name TEXT, description TEXT,
    result TEXT, charged_mah INTEGER, discharged_mah INTEGER, end_mv INTEGER, ir_mohm INTEGER,
    max_temp INTEGER, seconds INTEGER);
CREATE TABLE IF NOT EXISTS samples (
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE, t REAL NOT NULL,
    status INTEGER, mv INTEGER, ma INTEGER, mah INTEGER, temp INTEGER);
CREATE INDEX IF NOT EXISTS samples_run ON samples(run_id, t);
CREATE TABLE IF NOT EXISTS presets (id TEXT PRIMARY KEY, name TEXT NOT NULL, program TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""

RUN_COLS = ("id, slot, cell_id, started, ended, source, preset_name, program, chemistry, mode_name, "
            "description, result, charged_mah, discharged_mah, end_mv, ir_mohm, max_temp, seconds")


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        self._add_columns("cells", size="TEXT", color="TEXT", number="INTEGER", model="TEXT", mark="TEXT")
        # A cell's marking was a number at first; it is free text now ("2025-1"). The old INTEGER
        # column would turn "007" into 7, so the text lives in its own column.
        self.db.execute("UPDATE cells SET mark = CAST(number AS TEXT) WHERE mark IS NULL AND number IS NOT NULL")
        self._add_columns("runs", end_state="TEXT")
        self._add_columns("presets", size="TEXT")
        # Runs left open by a crash/restart: close them at their last sample.
        self.db.execute("""UPDATE runs SET result = 'Logging interrupted',
            ended = COALESCE((SELECT started + MAX(t) FROM samples WHERE run_id = runs.id), started)
            WHERE ended IS NULL""")
        self.db.commit()

    def _add_columns(self, table, **cols) -> None:
        have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
        for name, kind in cols.items():
            if name not in have:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

    def _rows(self, sql, args=()):
        return [dict(r) for r in self.db.execute(sql, args)]

    # runs
    def begin_run(self, slot, source, cell_id=None, preset_name=None, program=None, chemistry=None,
                  mode_name=None, description=None) -> int:
        cur = self.db.execute(
            "INSERT INTO runs (slot, cell_id, started, source, preset_name, program, chemistry, mode_name, description)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (slot, cell_id, time.time(), source, preset_name, json.dumps(program) if program else None,
             chemistry, mode_name, description))
        self.db.commit()
        return cur.lastrowid

    def add_sample(self, run_id, t, st) -> None:
        self.db.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?)",
                        (run_id, round(t, 1), st.status, st.mv, st.ma, st.mah, st.temp))
        self.db.commit()

    def end_run(self, run_id, **summary) -> None:
        sets = ", ".join(f"{k} = ?" for k in summary)
        self.db.execute(f"UPDATE runs SET ended = ?, {sets} WHERE id = ?", (time.time(), *summary.values(), run_id))
        self.db.commit()

    def runs(self, cell_id=None, limit=300):
        where, args = ("WHERE r.cell_id = ?", (cell_id,)) if cell_id else ("", ())
        return self._rows(f"SELECT r.*, c.label AS cell_label FROM runs r LEFT JOIN cells c ON c.id = r.cell_id "
                          f"{where} ORDER BY r.started DESC LIMIT ?", (*args, limit))

    def run(self, run_id):
        rows = self._rows("SELECT r.*, c.label AS cell_label FROM runs r LEFT JOIN cells c ON c.id = r.cell_id "
                          "WHERE r.id = ?", (run_id,))
        if not rows:
            return None
        rows[0]["program"] = json.loads(rows[0]["program"]) if rows[0]["program"] else None
        rows[0]["samples"] = [list(r) for r in self.db.execute(
            "SELECT t, status, mv, ma, mah, temp FROM samples WHERE run_id = ? ORDER BY t", (run_id,))]
        return rows[0]

    def last_run_id(self, slot):
        row = self.db.execute("SELECT id FROM runs WHERE slot = ? ORDER BY started DESC LIMIT 1", (slot,)).fetchone()
        return row[0] if row else None

    def set_run_cell(self, run_id, cell_id) -> None:
        self.db.execute("UPDATE runs SET cell_id = ? WHERE id = ?", (cell_id, run_id))
        self.db.commit()

    def delete_run(self, run_id) -> None:
        self.db.execute("DELETE FROM runs WHERE id = ?", (run_id,))
        self.db.commit()

    # cells
    def cells(self):
        """Each cell with its most recent run (-> last known state) and most recent
        completed capacity measurement (-> last test result)."""
        rows = self._rows("""
            SELECT c.*,
                   (SELECT COUNT(*) FROM runs WHERE cell_id = c.id) AS run_count,
                   lr.started AS last_run, lr.ended AS last_ended, lr.end_state AS last_end_state,
                   lr.result AS last_result, lr.mode_name AS last_mode, lr.preset_name AS last_preset_name,
                   lt.id AS test_run, lt.discharged_mah AS test_mah, lt.ir_mohm AS test_ir, lt.started AS test_time
            FROM cells c
            LEFT JOIN runs lr ON lr.id = (SELECT id FROM runs WHERE cell_id = c.id ORDER BY started DESC LIMIT 1)
            LEFT JOIN runs lt ON lt.id = (SELECT id FROM runs WHERE cell_id = c.id AND result = 'Finished'
                AND discharged_mah > 0 AND mode_name IN ('Refresh', 'Cycle', 'Break-in')
                ORDER BY started DESC LIMIT 1)
            ORDER BY c.size, c.color, c.label""")
        for r in rows:
            r["number"] = r.pop("mark")                  # what the page calls it
        natural = lambda t: [(0, int(x), "") if x.isdigit() else (1, 0, x.lower()) for x in re.findall(r"\d+|\D+", t or "")]
        return sorted(rows, key=lambda r: (r["size"] or "", r["color"] or "", natural(r["number"]), r["label"]))

    def cell(self, cell_id):
        rows = self._rows("SELECT * FROM cells WHERE id = ?", (cell_id,))
        return rows[0] if rows else None

    def save_cell(self, cell_id, label, size, color, number, chemistry, nominal_mah, notes, preset_id,
                  model=None) -> int:
        number = str(number)
        vals = (label, size, color, number, int(number) if number.isdigit() and len(number) < 18 else None,
                chemistry, nominal_mah, notes, preset_id, model)
        if cell_id:
            self.db.execute("UPDATE cells SET label=?, size=?, color=?, mark=?, number=?, chemistry=?, nominal_mah=?, "
                            "notes=?, preset_id=?, model=? WHERE id=?", (*vals, cell_id))
        else:
            cell_id = self.db.execute(
                "INSERT INTO cells (label, size, color, mark, number, chemistry, nominal_mah, notes, preset_id, model, created) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (*vals, time.time())).lastrowid
        self.db.commit()
        return cell_id

    def delete_cell(self, cell_id) -> None:
        self.db.execute("DELETE FROM cells WHERE id = ?", (cell_id,))
        self.db.commit()

    # presets
    def custom_presets(self):
        return [{"id": r["id"], "name": r["name"], "size": r["size"], "program": json.loads(r["program"])}
                for r in self.db.execute("SELECT * FROM presets ORDER BY name")]

    def save_preset(self, pid, name, program: dict, size=None) -> None:
        self.db.execute("INSERT OR REPLACE INTO presets (id, name, program, size) VALUES (?,?,?,?)",
                        (pid, name, json.dumps(program), size))
        self.db.commit()

    def delete_preset(self, pid) -> None:
        self.db.execute("DELETE FROM presets WHERE id = ?", (pid,))
        self.db.commit()

    # small settings
    def get(self, key, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value)))
        self.db.commit()
