#!/usr/bin/env python3
"""Generate the cheap S4 dry-run model: a 20 mm box with variable length/width."""

from pathlib import Path

BASE = Path(__file__).resolve().parent


def build():
    import FreeCAD as App
    doc = App.newDocument("study_small")
    block = doc.addObject("Part::Box", "Block")
    block.Length = 20.0
    block.Width = 20.0
    block.Height = 20.0
    doc.recompute()
    path = BASE / "model.FCStd"
    doc.saveAs(str(path))
    App.closeDocument(doc.Name)
    print("fixture:", path)


if __name__ == "__main__":
    build()
