#!/usr/bin/env python3
"""Generate the T-097 sketch-constraint fixture.

A 20 mm box plus a sketch with two dimensional constraints, so study
parameters can bind real sketch constraints without changing the meshed part.
"""

from pathlib import Path


def base_dir():
    try:
        return Path(__file__).resolve().parent
    except NameError:
        return Path.cwd()


def build():
    import FreeCAD as App
    import Part
    import Sketcher
    base = base_dir()
    doc = App.newDocument("study_sketch")
    block = doc.addObject("Part::Box", "Block")
    block.Length = 20.0
    block.Width = 20.0
    block.Height = 20.0
    sketch = doc.addObject("Sketcher::SketchObject", "Sketch")
    sketch.addGeometry(Part.LineSegment(App.Vector(0, 0, 0), App.Vector(20, 0, 0)))
    sketch.addGeometry(Part.LineSegment(App.Vector(0, 0, 0), App.Vector(0, 20, 0)))
    sketch.addConstraint(Sketcher.Constraint("DistanceX", 0, 20.0))
    sketch.addConstraint(Sketcher.Constraint("DistanceY", 1, 20.0))
    doc.recompute()
    path = base / "model.FCStd"
    doc.saveAs(str(path))
    App.closeDocument(doc.Name)
    print("fixture:", path)
    return path


build()
