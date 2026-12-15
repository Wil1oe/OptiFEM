#!/usr/bin/env python3
"""Generate a PartDesign Body + Pad fixture for parts enumeration.

    freecadcmd -c "import runpy; runpy.run_path('tests/fixtures/generate_partdesign_fixture.py', run_name='__main__')"
"""

from pathlib import Path

BASE = Path(__file__).resolve().parent / "s2_ui"


def build():
    import FreeCAD as App
    import Part

    BASE.mkdir(parents=True, exist_ok=True)
    doc = App.newDocument("s2_partdesign")
    body = doc.addObject("PartDesign::Body", "Body")
    sketch = body.newObject("Sketcher::SketchObject", "Sketch")
    sketch.addGeometry(Part.Circle(App.Vector(0, 0, 0), App.Vector(0, 0, 1), 10.0), False)
    pad = body.newObject("PartDesign::Pad", "Pad")
    pad.Profile = sketch
    pad.Length = 20.0
    body.Tip = pad
    doc.recompute()
    path = BASE / "partdesign.FCStd"
    doc.saveAs(str(path))
    print("fixture:", path, "body solids:", len(body.Shape.Solids))
    App.closeDocument(doc.Name)


if __name__ == "__main__":
    raise SystemExit("S0–S6 fixture removed by operator decision (T-206): this generator writes tests/fixtures/s2_ui "
                     "and is disabled so the deleted fixture is not recreated")
    build()
