#!/usr/bin/env python3
"""Generate the T-096 cantilever fixture: 100 x 10 x 10 mm bar, beam along +x.

Runs either directly (python3 generate_model.py) or through FreeCAD with
freecad.cmd -c "exec(open('generate_model.py').read())", where __file__ is
undefined; the working directory is used in that case.
"""

from pathlib import Path


def base_dir():
    try:
        return Path(__file__).resolve().parent
    except NameError:
        return Path.cwd()


def build():
    import FreeCAD as App
    base = base_dir()
    doc = App.newDocument("study_cantilever")
    block = doc.addObject("Part::Box", "Block")
    block.Length = 100.0   # x, beam axis
    block.Width = 10.0     # y
    block.Height = 10.0    # z
    doc.recompute()
    path = base / "model.FCStd"
    doc.saveAs(str(path))
    App.closeDocument(doc.Name)
    print("fixture:", path)
    return path


build()
