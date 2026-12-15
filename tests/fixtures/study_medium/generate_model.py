#!/usr/bin/env python3
"""Generate the S4 medium fixture: 100 mm box, ~150k C3D4 after meshing."""

from pathlib import Path


def build():
    import FreeCAD as App
    doc = App.newDocument("study_medium")
    block = doc.addObject("Part::Box", "Block")
    block.Length = 100.0
    block.Width = 100.0
    block.Height = 100.0
    doc.recompute()
    path = Path(__file__).resolve().parent / "model.FCStd"
    doc.saveAs(str(path))
    App.closeDocument(doc.Name)
    print("fixture:", path)


if __name__ == "__main__":
    build()
