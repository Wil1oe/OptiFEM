"""T-255 golden fixture: two clamped plates with clearance holes and one M10 bolt.

    Plate_Lower  z 0..8,  Plate_Upper z 8..16, both 50 x 40 mm, a 11 mm hole at the origin.
    Bolt (solid mode only): M10, round head 20 mm on the upper plate (bearing face z = 16),
    shank 16 mm grip, fused nut 20 mm under the lower plate (bearing face z = 0).

Well posed (unlike the S3-v3 joint_baseline): the bolt sits in a clearance hole, the head
and nut bear on annular faces, nothing overlaps. Closed forms (core.fasteners.hand_calc):
bolt force = preload; shank stress = F / (pi d^2 / 4); bearing pressure = F / annulus area.

usage (inside FreeCAD): build(path, solid_bolt) -> path; the test builds into a temp dir.
"""

import FreeCAD
import Part

PLATE_X, PLATE_Y, PLATE_T = 50.0, 40.0, 8.0
HOLE_D = 11.0
BOLT_D = 10.0
HEAD_D = 20.0
GRIP = 2 * PLATE_T
AXIS = (0.0, 0.0, -1.0)      # head -> nut
HEAD_POINT = (0.0, 0.0, GRIP)


def plate(name, doc, z0):
    box = Part.makeBox(PLATE_X, PLATE_Y, PLATE_T, FreeCAD.Vector(-PLATE_X / 2, -PLATE_Y / 2, z0))
    hole = Part.makeCylinder(HOLE_D / 2.0, PLATE_T + 2.0, FreeCAD.Vector(0, 0, z0 - 1.0))
    obj = doc.addObject("Part::Feature", name)
    obj.Shape = box.cut(hole)
    return obj


def build(path, solid_bolt=False):
    doc = FreeCAD.newDocument("joint_bolt")
    plate("Plate_Lower", doc, 0.0)
    upper = plate("Plate_Upper", doc, PLATE_T)
    # run_study.py needs one sampled parameter; this one is bound to a property that no
    # geometry reads (the model is the same at every sample): a dummy "knob".
    upper.addProperty("App::PropertyFloat", "Knob", "OptiFEM")
    upper.Knob = 1.0
    if solid_bolt:
        from OptiFEM.core import fasteners
        fasteners.add_bolt_body(doc, "Bolt", diameter=BOLT_D, grip_length=GRIP,
                                head_diameter=HEAD_D, nut_diameter=HEAD_D,
                                point=HEAD_POINT, axis=AXIS)
    doc.recompute()
    doc.saveAs(str(path))
    FreeCAD.closeDocument(doc.Name)
    return path
