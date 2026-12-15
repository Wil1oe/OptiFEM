"""Build the OptiFEM sample model (examples/sample-study/sample-model.FCStd).

A small bolted bracket that uses every study feature:

    Base_Plate   120 x W x T plate, z = -T .. 0, clearance hole at (-40, 0)
    Clamp_Plate  120 x W x T plate, z = 0 .. T, same hole (bolted onto Base_Plate)
    Tube         vertical tube on Clamp_Plate at x = Tube_Offset (orthotropic material)
    Plug         solid plug in the bottom of the tube (bonded to tube and plate)
    Bolt         M10 bolt through both plates (solid bolt body, pretensioned)

Every dimension is an expression on the spreadsheet 'Params', so OptiFEM can
change the design and Apply optimum can write the result back.

Run headless from this folder:

    freecad.cmd -c "exec(open('build_model.py').read())"

(any FreeCAD 1.x console works; the snap's command is freecad.cmd).
"""

import os
import sys

import FreeCAD as App

HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
OUT = os.path.join(HERE, "sample-model.FCStd")
REPO_MOD = os.path.abspath(os.path.join(HERE, "..", "..", "Mod"))

# (alias, value or formula, note)
PARAMS = [
    ("Tube_OD", 40.0, "continuous parameter: tube outside diameter [mm]"),
    ("Tube_Wall", 4.0, "integer parameter: tube wall [mm]"),
    ("Plate_Width", 80.0, "discrete parameter: plate width [mm]"),
    ("Tube_Offset", 20.0, "continuous parameter: tube centre from the plate centre [mm]"),
    ("Plug_Length", 40.0, "inactive parameter: plug length [mm]"),
    ("Plate_Thickness", 8.0, "fixed (no range): plate thickness [mm]; the bolt grip is 2 x 8"),
    ("Tube_Length", 200.0, "fixed (no range): tube length [mm]"),
    ("Plug_D", "=Tube_OD - 2 * Tube_Wall", "derived parameter: plug diameter = tube bore [mm]"),
]

PLATE_LENGTH = 120.0
BOLT_X = -40.0
BOLT_D = 10.0
HOLE_D = 11.0
HEAD_D = 20.0

P = "Params."


def params_sheet(doc):
    sheet = doc.addObject("Spreadsheet::Sheet", "Params")
    sheet.Label = "Params"
    for col, text in zip("ABC", ("Parameter", "Value", "Note")):
        sheet.set("%s1" % col, text)
    for row, (alias, value, note) in enumerate(PARAMS, start=2):
        sheet.set("A%d" % row, alias)
        sheet.set("B%d" % row, value if isinstance(value, str) else "%.12g" % value)
        sheet.setAlias("B%d" % row, alias)
        sheet.set("C%d" % row, note)
    return sheet


def body(doc, name):
    obj = doc.addObject("PartDesign::Body", name)
    obj.Label = name
    return obj


def feature(doc, owner, kind, tag, placement, **expressions):
    obj = doc.addObject("PartDesign::" + kind, "%s_%s" % (owner.Name, tag))
    owner.addObject(obj)
    for prop, value in expressions.items():
        if isinstance(value, str):
            obj.setExpression(prop, value)
        else:
            setattr(obj, prop, value)
    obj.setExpression("Placement", placement)
    if hasattr(obj, "Refine"):
        obj.Refine = False
    return obj


def plate(doc, name, z0):
    """Plate x -60..60, y centred, z0 .. z0 + T, with the bolt clearance hole."""
    owner = body(doc, name)
    feature(doc, owner, "AdditiveBox", "Plate",
            "placement(vector(%g; -%sPlate_Width / 2; %s); rotationz(0))"
            % (-PLATE_LENGTH / 2, P, z0),
            Length=PLATE_LENGTH, Width=P + "Plate_Width", Height=P + "Plate_Thickness")
    feature(doc, owner, "SubtractiveCylinder", "Hole",
            "placement(vector(%g; 0; %s - 1); rotationz(0))" % (BOLT_X, z0),
            Radius=HOLE_D / 2, Height="%sPlate_Thickness + 2" % P)
    return owner


def build(path=OUT):
    doc = App.newDocument("sample_model")
    params_sheet(doc)
    doc.recompute()

    plate(doc, "Base_Plate", "-%sPlate_Thickness" % P)
    plate(doc, "Clamp_Plate", "0")

    tube = body(doc, "Tube")
    base = "vector(%sTube_Offset; 0; %sPlate_Thickness)" % (P, P)
    feature(doc, tube, "AdditiveCylinder", "Outer", "placement(%s; rotationz(0))" % base,
            Radius="%sTube_OD / 2" % P, Height=P + "Tube_Length")
    feature(doc, tube, "SubtractiveCylinder", "Bore",
            "placement(vector(%sTube_Offset; 0; %sPlate_Thickness - 1); rotationz(0))" % (P, P),
            Radius="%sPlug_D / 2" % P, Height="%sTube_Length + 2" % P)

    plug = body(doc, "Plug")
    feature(doc, plug, "AdditiveCylinder", "Plug", "placement(%s; rotationz(0))" % base,
            Radius="%sPlug_D / 2" % P, Height=P + "Plug_Length")

    # The bolt is a plain solid (head, shank, nut): the grip is fixed at 2 x 8 mm.
    if REPO_MOD not in sys.path:
        sys.path.insert(0, REPO_MOD)
    for name in [n for n in sys.modules if n == "OptiFEM" or n.startswith("OptiFEM.")]:
        del sys.modules[name]
    from OptiFEM.core import fasteners
    fasteners.add_bolt_body(doc, "Bolt", diameter=BOLT_D, grip_length=16.0,
                            head_diameter=HEAD_D, nut_diameter=HEAD_D,
                            point=(BOLT_X, 0.0, 8.0), axis=(0.0, 0.0, -1.0))

    doc.recompute()
    for obj in doc.Objects:
        if obj.TypeId == "PartDesign::Body":
            for child in obj.Group:
                if child is not obj.Tip and hasattr(child, "Visibility"):
                    child.Visibility = False
    bad = [o.Name for o in doc.Objects if "Invalid" in o.State or "Error" in o.State]
    if bad:
        raise RuntimeError("recompute failed: %s" % bad)
    doc.saveAs(path)
    for name in ("Base_Plate", "Clamp_Plate", "Tube", "Plug", "Bolt"):
        shape = doc.getObject(name).Shape
        print("%-12s volume %10.1f mm3  bbox %s" % (name, shape.Volume, shape.BoundBox))
    App.closeDocument(doc.Name)
    print("saved", path)
    return path


build()
