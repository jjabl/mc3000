"""Built-in presets: named, complete programs, grouped by battery size.
Custom presets live in the database."""

from __future__ import annotations

import dataclasses

from .protocol import (LITHIUM, MODE_CHARGE, MODE_CYCLE, MODE_DISCHARGE, MODE_REFRESH,
                       MODE_STORAGE_BREAKIN, Program)

# Battery sizes: the grouping for programs and the "type" of a tracked cell.
SIZES = [
    {"id": "AA", "label": "AA", "chemistry": "NiMH"},
    {"id": "AAA", "label": "AAA", "chemistry": "NiMH"},
    {"id": "18650", "label": "18650 / 21700", "chemistry": "LiIon"},
    {"id": "LIR2032", "label": "LIR2032 coin", "chemistry": "LiIon"},
]
SIZE_IDS = [s["id"] for s in SIZES]

# Marker colours for tracked cells (a cell is identified by size + colour + number).
COLORS = [
    ("Red", "#dc3c3d"), ("Orange", "#f47230"), ("Yellow", "#f2c200"), ("Green", "#0aac23"),
    ("Blue", "#257de0"), ("Purple", "#8e5bd9"), ("Pink", "#e86aa6"), ("Brown", "#8a5a3c"),
    ("Black", "#222222"), ("Grey", "#999999"), ("White", "#ffffff"),
]
COLOR_NAMES = [c[0] for c in COLORS]


# Common cells and the capacity printed on them: a quick way to fill in a cell's
# nominal capacity, which is what programs are fine-tuned from (see tune()).
MODELS = {
    "AA": [("Eneloop", 1900), ("Eneloop Pro", 2500), ("Amazon Basics", 2000), ("Amazon Basics High Capacity", 2400)],
    "AAA": [("Eneloop", 750), ("Eneloop Pro", 930), ("Amazon Basics", 800), ("Amazon Basics High Capacity", 850)],
    "18650": [],
    "LIR2032": [("LIR2032", 40)],
}


def tune(p: Program, nominal_mah: int | None, exact: bool = False) -> tuple[Program, str | None]:
    """Fit a program to a cell of known capacity: the safety cut-off becomes 135 % of
    nominal, and break-in takes its capacity and currents from the cell. A tracked cell's
    capacity only ever tightens the cut-off; a capacity typed in for this one start
    (exact=True) sets it either way, so an unusually large cell is not cut off early.
    Returns the program to run and a note describing the change."""
    if not nominal_mah:
        return p, None
    if p.is_breakin:
        q = dataclasses.replace(p, capacity_mah=nominal_mah, charge_ma=max(50, nominal_mah // 10),
                                discharge_ma=max(50, nominal_mah // 5), reduce_ma=None)
        note = f"break-in set for a {nominal_mah} mAh cell"
    else:
        step = 50 if nominal_mah >= 500 else 5
        cap = round(nominal_mah * 1.35 / step) * step
        if p.capacity_mah and p.capacity_mah <= cap and not exact:
            return p, None
        q = dataclasses.replace(p, capacity_mah=cap)
        note = f"capacity cut-off {cap} mAh (135 % of {'the entered' if exact else 'the cell\'s'} {nominal_mah} mAh)"
    q.validate()
    return (q, note) if q != p else (p, None)


def kind_of(p: Program) -> str:
    """'charge' = leaves the cell ready to use or store; 'test' = measures or exercises it."""
    if p.mode == MODE_CHARGE or (p.mode == MODE_STORAGE_BREAKIN and p.chem_code in LITHIUM):
        return "charge"
    return "test"


def _p(pid, size, label, **kw):
    return {"id": pid, "size": size, "label": label, "builtin": True, "program": Program(**kw)}


def _nimh(size, cap, fast, normal, slow, nominal):
    """cap: capacity cut-off, ~135 % of a large cell of this size (backstop for a missed -dV)."""
    s = size.lower()
    return [
        _p(f"{s}-fast", size, f"Dangerously fast · {fast / 1000:.1f} A", chemistry="NiMH", mode=MODE_CHARGE,
           charge_ma=fast, capacity_mah=cap, cut_time_min=120),
        _p(f"{s}-normal", size, f"Normal · {normal / 1000:.1f} A", chemistry="NiMH", mode=MODE_CHARGE,
           charge_ma=normal, capacity_mah=cap, cut_time_min=240),
        _p(f"{s}-max", size, f"Max capacity · {slow / 1000:.1f} A", chemistry="NiMH", mode=MODE_CHARGE,
           charge_ma=slow, capacity_mah=cap, cut_time_min=480),
        _p(f"{s}-test", size, "Capacity test · charge, discharge, charge", chemistry="NiMH", mode=MODE_REFRESH,
           charge_ma=normal, discharge_ma=normal // 2, capacity_mah=cap),
        _p(f"{s}-discharge", size, f"Discharge · {normal / 2000:.1f} A to 1.0 V", chemistry="NiMH",
           mode=MODE_DISCHARGE, discharge_ma=normal // 2),
        _p(f"{s}-breakin", size, f"Break-in · {nominal} mAh cell, about 40 h", chemistry="NiMH",
           mode=MODE_STORAGE_BREAKIN, capacity_mah=nominal, charge_ma=nominal // 10, discharge_ma=nominal // 5),
    ]


BUILTIN = [
    *_nimh("AA", cap=3400, fast=2000, normal=1000, slow=500, nominal=2000),
    *_nimh("AAA", cap=1300, fast=800, normal=400, slow=200, nominal=800),
    # Li-ion: capacity cut-off off (CC/CV ends on current; capacities vary too much for one number).
    _p("18650-fast", "18650", "Dangerously fast · 2.0 A", chemistry="LiIon", mode=MODE_CHARGE,
       charge_ma=2000, cut_time_min=240),
    _p("18650-normal", "18650", "Normal · 0.5 A", chemistry="LiIon", mode=MODE_CHARGE,
       charge_ma=500, end_ma=75, cut_time_min=720),
    _p("18650-max", "18650", "Max capacity · 0.2 A", chemistry="LiIon", mode=MODE_CHARGE,
       charge_ma=200, end_ma=25, cut_time_min=1440),
    _p("18650-storage", "18650", "Storage · 3.70 V", chemistry="LiIon", mode=MODE_STORAGE_BREAKIN,
       charge_ma=1000, discharge_ma=500),
    _p("18650-test", "18650", "Capacity test · charge, discharge, charge", chemistry="LiIon",
       mode=MODE_REFRESH, charge_ma=1000, discharge_ma=1000),
    _p("18650-discharge", "18650", "Discharge · 1.0 A to 3.0 V", chemistry="LiIon", mode=MODE_DISCHARGE,
       discharge_ma=1000),
    _p("18650-cycle3", "18650", "3 cycles · charge, discharge, charge", chemistry="LiIon", mode=MODE_CYCLE,
       charge_ma=1000, discharge_ma=1000, cycles=3, cycle_mode="C>D>C"),
    # LIR2032: rechargeable Li-ion coin cell, about 40 mAh. 50 mA is the charger's minimum current and
    # already a little over 1C for these cells, so there is only one speed. NEVER for CR2032 (not rechargeable).
    _p("lir2032-charge", "LIR2032", "Charge · 0.05 A (charger minimum)", chemistry="LiIon", mode=MODE_CHARGE,
       charge_ma=50, end_ma=10, capacity_mah=60, cut_time_min=120),
    _p("lir2032-storage", "LIR2032", "Storage · 3.70 V", chemistry="LiIon", mode=MODE_STORAGE_BREAKIN,
       charge_ma=50, discharge_ma=50, end_ma=10, reduce_ma=50, capacity_mah=60, cut_time_min=120),
    _p("lir2032-test", "LIR2032", "Capacity test · charge, discharge, charge", chemistry="LiIon",
       mode=MODE_REFRESH, charge_ma=50, discharge_ma=50, end_ma=10, reduce_ma=50, capacity_mah=60),
    _p("lir2032-discharge", "LIR2032", "Discharge · 0.05 A to 3.0 V", chemistry="LiIon", mode=MODE_DISCHARGE,
       discharge_ma=50, reduce_ma=50),
]

for _preset in BUILTIN:
    _preset["program"].validate()
    _preset["name"] = f'{_preset["size"]} · {_preset["label"]}'
