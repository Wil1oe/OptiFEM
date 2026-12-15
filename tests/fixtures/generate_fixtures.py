#!/usr/bin/env python3
"""Generate S1 FreeCAD fixture models. Run with freecadcmd."""
import FreeCAD as App
import Part
from pathlib import Path

BASE = Path(__file__).resolve().parent

def save(folder, shape):
    doc = App.newDocument(folder)
    obj = doc.addObject("Part::Feature", "Solid")
    obj.Shape = shape
    doc.recompute()
    doc.saveAs(str(BASE / folder / "model.FCStd"))
    App.closeDocument(doc.Name)

def cantilever():
    outer = Part.makeCylinder(10, 200, App.Vector(0,0,0), App.Vector(1,0,0))
    inner = Part.makeCylinder(7, 200, App.Vector(0,0,0), App.Vector(1,0,0))
    save("cantilever", outer.cut(inner))

def plate_hole():
    plate = Part.makeBox(200, 100, 6)
    hole = Part.makeCylinder(10, 12, App.Vector(100,50,-3), App.Vector(0,0,1))
    save("plate_hole", plate.cut(hole))

def joint_baseline():
    lower = Part.makeBox(120, 60, 8)
    upper = Part.makeBox(120, 60, 8, App.Vector(0,0,10))
    bolt = Part.makeCylinder(6, 18, App.Vector(60,30,0), App.Vector(0,0,1))
    save("joint_baseline", lower.fuse(upper).fuse(bolt))

if __name__ == "__main__":
    cantilever()
    plate_hole()
    joint_baseline()
    print("generated cantilever, plate_hole, joint_baseline")
