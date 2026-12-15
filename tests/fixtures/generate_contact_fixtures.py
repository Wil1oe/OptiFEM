#!/usr/bin/env python3
"""Generate the three S3 contact-bootstrap fixtures.

    freecadcmd -c "import runpy; runpy.run_path('tests/fixtures/generate_contact_fixtures.py', run_name='__main__')"
"""

from pathlib import Path

BASE = Path(__file__).resolve().parent / "contacts"


def _save(doc, name):
    BASE.mkdir(parents=True, exist_ok=True)
    path = BASE / name
    doc.saveAs(str(path))
    print("fixture:", path)
    import FreeCAD
    FreeCAD.closeDocument(doc.Name)


def two_blocks():
    import FreeCAD as App
    import Part
    doc = App.newDocument("contact_two_blocks")
    a = doc.addObject("Part::Box", "BlockA")
    a.Length = a.Width = a.Height = 20.0
    b = doc.addObject("Part::Box", "BlockB")
    b.Length = b.Width = b.Height = 20.0
    b.Placement.Base = App.Vector(20.0, 0, 0)
    doc.recompute()
    _save(doc, "two_blocks.FCStd")


def plate_shaft():
    import FreeCAD as App
    import Part
    doc = App.newDocument("contact_plate_shaft")
    plate = doc.addObject("Part::Box", "Plate")
    plate.Length = 40.0
    plate.Width = 40.0
    plate.Height = 6.0
    plate.Placement.Base = App.Vector(-20.0, -20.0, 0.0)
    hole = Part.makeCylinder(3.0, 8.0, App.Vector(0, 0, -1.0), App.Vector(0, 0, 1))
    plate_shape = plate.Shape.cut(hole)
    plate_obj = doc.addObject("Part::Feature", "PlateWithHole")
    plate_obj.Shape = plate_shape
    doc.removeObject(plate.Name)
    shaft = doc.addObject("Part::Cylinder", "Shaft")
    shaft.Radius = 2.9
    shaft.Height = 8.0
    shaft.Placement.Base = App.Vector(0, 0, -1.0)
    doc.recompute()
    _save(doc, "plate_shaft.FCStd")


def moved_variant():
    import FreeCAD as App
    doc = App.newDocument("contact_moved")
    a = doc.addObject("Part::Box", "BlockA")
    a.Length = a.Width = a.Height = 20.0
    b = doc.addObject("Part::Box", "BlockB")
    b.Length = b.Width = b.Height = 20.0
    b.Placement.Base = App.Vector(22.0, 0, 0)   # intentional 2 mm offset
    doc.recompute()
    _save(doc, "moved.FCStd")


def build():
    two_blocks()
    plate_shaft()
    moved_variant()


if __name__ == "__main__":
    build()
