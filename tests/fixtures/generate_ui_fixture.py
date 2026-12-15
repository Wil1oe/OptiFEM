#!/usr/bin/env python3
"""Generate the S2 UI smoke fixtures.

Creates:
  tests/fixtures/s2_ui/model.FCStd   Plate + Bolt + Params alias + named constraint
  tests/fixtures/s2_ui/other.FCStd   a second document for the document-switch check
  tests/fixtures/s2_ui/study.json    study with one fixed parameter and two parts

Run under FreeCAD:

    freecadcmd -c "import runpy; runpy.run_path('tests/fixtures/generate_ui_fixture.py', run_name='__main__')"
"""

import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent / "s2_ui"
ROOT = Path(__file__).resolve().parents[2]


def _sheet(doc, App):
    sheet = doc.addObject("Spreadsheet::Sheet", "Params")
    doc.recompute()
    sheet.set("B1", "8")
    sheet.setAlias("B1", "wall")
    return sheet


def _sketch(doc, App, Part, Sketcher):
    sketch = doc.addObject("Sketcher::SketchObject", "Sketch")
    sketch.addGeometry(Part.LineSegment(App.Vector(0, 0, 0), App.Vector(6, 0, 0)), False)
    index = sketch.addConstraint(Sketcher.Constraint("Distance", 0, 6.0))
    try:
        sketch.renameConstraint(index, "boss_dia")
    except Exception:
        sketch.Constraints[index].Name = "boss_dia"
    return sketch


def build_main(App, Part, Sketcher):
    doc = App.newDocument("s2_ui")
    plate = doc.addObject("Part::Box", "Plate")
    plate.Length = 120.0
    plate.Width = 60.0
    plate.Height = 8.0
    bolt = doc.addObject("Part::Cylinder", "Bolt")
    bolt.Radius = 6.0
    bolt.Height = 18.0
    bolt.Placement.Base = App.Vector(60.0, 30.0, 0.0)
    _sheet(doc, App)
    _sketch(doc, App, Part, Sketcher)
    doc.recompute()
    path = BASE / "model.FCStd"
    doc.saveAs(str(path))
    App.closeDocument(doc.Name)
    print("fixture:", path)


def build_other(App):
    doc = App.newDocument("s2_ui_other")
    bracket = doc.addObject("Part::Box", "Bracket")
    bracket.Length = 40.0
    bracket.Width = 20.0
    bracket.Height = 5.0
    doc.recompute()
    path = BASE / "other.FCStd"
    doc.saveAs(str(path))
    App.closeDocument(doc.Name)
    print("fixture:", path)


def write_study():
    from OptiFEM.core import study as study_writer

    data = study_writer.empty_study("ui_smoke", "model.FCStd")
    data["parameters"] = [
        {"id": "wall", "label": "Wall", "type": "continuous", "min": 2.0, "max": 12.0,
         "step": 0.5, "unit": "mm", "active": True, "fixed": True, "group": "shell",
         "binding": {"kind": "spreadsheet", "object": "Params", "cell": "B1",
                     "alias": "wall"}},
        {"id": "boss_dia", "label": "Boss diameter", "type": "discrete",
         "values": [5.0, 6.0, 8.0], "unit": "mm", "active": True, "fixed": False,
         "group": "sketch",
         "binding": {"kind": "constraint", "sketch": "Sketch", "constraint_index": 0}},
    ]
    data["parts"] = [
        {"name": "Plate", "role": "structure", "material": "5083-H116",
         "material_axis": {"kind": "global"}},
        {"name": "Bolt", "role": "bolt", "material": "Steel",
         "material_axis": {"kind": "global"}, "preload_mode": "all", "preload_N": 20200.0},
    ]
    data["loads"] = [
        {"id": "LC1", "type": "force",
         "target": {"part": "Plate", "sub": "Face1", "kind": "face"},
         "magnitude": 1000.0, "unit": "N", "direction": [0, 0, -1.0],
         "edge": "", "moment": None, "tag": "service"},
        {"id": "LC2", "type": "weight",
         "target": {"part": "Bolt", "sub": "", "kind": "face"},
         "magnitude": 5.0, "unit": "kg", "direction": [0, 0, -1.0],
         "edge": "", "moment": None, "tag": "factored"},
    ]
    data["ui"] = {"working_dir": ".", "seed": -3}
    path = BASE / "study.json"
    study_writer.save(path, data)
    print("study:", path)


def build():
    import FreeCAD as App
    import Part
    import Sketcher

    sys.path.insert(0, str(ROOT / "Mod"))
    BASE.mkdir(parents=True, exist_ok=True)
    build_main(App, Part, Sketcher)
    build_other(App)
    write_study()


if __name__ == "__main__":
    raise SystemExit("S0–S6 fixture removed by operator decision (T-206): this generator writes tests/fixtures/s2_ui "
                     "and is disabled so the deleted fixture is not recreated")
    build()
