#!/usr/bin/env python3
"""Generate the T-112 tube+plug fixture headless (no operator files).

Tube: hollow cylinder (outer r=14, inner r=10.05, h=60) along +z.
Plug:  solid cylinder (r=10, h=20) at the bottom, sliding inside the tube.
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
    doc = App.newDocument("study_tube_plug")
    outer = doc.addObject("Part::Cylinder", "Outer")
    outer.Radius, outer.Height = 14.0, 60.0
    inner = doc.addObject("Part::Cylinder", "Inner")
    inner.Radius, inner.Height = 10.05, 60.0
    cut = doc.addObject("Part::Cut", "Tube")
    cut.Base, cut.Tool = outer, inner
    plug = doc.addObject("Part::Cylinder", "Plug")
    plug.Radius, plug.Height = 10.0, 20.0
    doc.recompute()
    path = base_dir() / "model.FCStd"
    doc.saveAs(str(path))
    App.closeDocument(doc.Name)
    print("fixture:", path)


build()
