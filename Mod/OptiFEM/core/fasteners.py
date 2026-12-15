"""Bolt pretension: study.json `bolts` entries, preload, bolt body, mesh surgery (T-255, F-08).

One bolt is described by one entry of study["bolts"] (SPECIFICATION 5.6, extended):

    {"name": "B1", "mode": "beam" | "solid",
     "diameter": 12.0,                 # shank (nominal) diameter, mm
     "axis": [1, 0, 0],                # head -> nut direction (unit or any length)
     "position": [x, y, z],            # a point ON the bolt axis, mm
     "axis_of": "Bolt_Sleeve_2",       # instead of axis/position: the axis of the
                                       # largest cylindrical face of that part
     "bearing_parts": ["Plate_Left", "Plate_Right"],   # optional
     "washer_diameter": 24.0,          # bearing (head/nut/washer) diameter, mm
     "preload_N": 26500                # or torque_Nm [+ nut_factor] or proof_fraction
                                       # [+ proof_MPa]
     "material": "Steel A4-70 Stainless Cold Worked (Bolt)",
     "part": "Bolt_B1"}                # solid mode: the bolt body part in the model

beam mode: no bolt solid. One B31 beam on the axis between the two bearing planes,
each end distributed-coupled (DCOUP3D) to the mesh nodes of the bearing parts inside
the washer circle on that plane; CalculiX *PRE-TENSION SECTION on the beam element
(the CalculiX pret3 pattern). The bolt force is exact by construction.

solid mode: the bolt is a solid body in the model (bolt_body_shape below); head and nut
bearing faces are tied to the plates by the study's contact pairs. The shank is cut at a
plane, the nodes on it are duplicated and tied back by *EQUATION MPCs that share one
control node carrying the preload force (split_cut below). CalculiX's own
*PRE-TENSION SECTION, SURFACE= is not used: it misreads the jagged element-face cut of an
unstructured tet mesh (37.9 kN for a 20.2 kN preload).

Pure python (no FreeCAD, no numpy) except bolt_body_shape/axis_from_object.
"""

import math

FASTENER_ERROR = "F001"
TET_TYPES = ("C3D4", "C3D10")      # split_cut: the corner nodes are nodes[:4]
DEFAULT_MATERIAL = "Steel A4-70 Stainless Cold Worked (Bolt)"
DEFAULT_NUT_FACTOR = 0.2
DEFAULT_PROOF_FRACTION = 0.7
MODES = ("beam", "solid")
CONTROL_NODE = 1000000


class FastenerError(ValueError):
    """An invalid or unusable bolt entry (code F001, message starts with it)."""


# ISO 261 coarse pitch, ISO 4017 head height k and ISO 4032 nut height m, ISO 7089
# washer outer diameter, by nominal diameter [mm].
COARSE_PITCH = {3: 0.5, 4: 0.7, 5: 0.8, 6: 1.0, 8: 1.25, 10: 1.5, 12: 1.75, 14: 2.0,
                16: 2.0, 20: 2.5, 24: 3.0, 30: 3.5, 36: 4.0}
HEAD_HEIGHT = {3: 2.0, 4: 2.8, 5: 3.5, 6: 4.0, 8: 5.3, 10: 6.4, 12: 7.5, 14: 8.8,
               16: 10.0, 20: 12.5, 24: 15.0, 30: 18.7, 36: 22.5}
NUT_HEIGHT = {3: 2.4, 4: 3.2, 5: 4.7, 6: 5.2, 8: 6.8, 10: 8.4, 12: 10.8, 14: 12.8,
              16: 14.8, 20: 18.0, 24: 21.5, 30: 25.6, 36: 31.0}
WASHER_OD = {3: 7.0, 4: 9.0, 5: 10.0, 6: 12.0, 8: 16.0, 10: 20.0, 12: 24.0, 14: 28.0,
             16: 30.0, 20: 37.0, 24: 44.0, 30: 56.0, 36: 66.0}


def _nearest(table, diameter):
    key = min(table, key=lambda item: abs(item - diameter))
    return table[key]


def pitch_of(diameter):
    return _nearest(COARSE_PITCH, diameter)


def stress_area(diameter, pitch=None):
    """Tensile stress area As = pi/4 (d - 0.9382 p)^2 [mm^2] (ISO 898-1)."""
    pitch = pitch_of(diameter) if pitch is None else float(pitch)
    return math.pi / 4.0 * (float(diameter) - 0.9382 * pitch) ** 2


def shank_area(diameter):
    return math.pi / 4.0 * float(diameter) ** 2


def washer_area(washer_diameter, hole_diameter):
    """Bearing annulus area [mm^2]."""
    return math.pi / 4.0 * (float(washer_diameter) ** 2 - float(hole_diameter) ** 2)


# ------------------------------------------------------------------ vectors
def _unit(vector, what="axis"):
    try:
        values = [float(v) for v in vector]
    except (TypeError, ValueError):
        raise FastenerError("%s: %s must be three numbers" % (FASTENER_ERROR, what))
    if len(values) != 3:
        raise FastenerError("%s: %s must be three numbers" % (FASTENER_ERROR, what))
    norm = math.sqrt(sum(v * v for v in values))
    if not norm > 0:
        raise FastenerError("%s: %s must not be the zero vector" % (FASTENER_ERROR, what))
    return [v / norm for v in values]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def perpendicular(axis):
    """A unit vector perpendicular to the (unit) axis (the beam's first section direction)."""
    axis = _unit(axis)
    helper = [1.0, 0.0, 0.0] if abs(axis[0]) < 0.9 else [0.0, 1.0, 0.0]
    d = _dot(helper, axis)
    vector = [h - d * a for h, a in zip(helper, axis)]
    return _unit(vector)


# ------------------------------------------------------------------ the entry
def is_fastener(entry):
    """True for an entry in the T-255 format (the pre-T-255 placeholder rows with
    only part/preload_N/pretension are not fasteners and are ignored)."""
    if not isinstance(entry, dict):
        return False
    return any(key in entry for key in ("mode", "diameter", "axis", "axis_of"))


def preload_of(entry):
    """(preload_N, how) from preload_N, torque_Nm (T = K F d) or proof_fraction.

    torque_Nm: F = T * 1000 / (K * d) with K = nut_factor (default 0.2, dry steel
    on steel; K lumps thread and underhead friction, VDI 2230 short form).
    proof_fraction: F = fraction * proof_MPa * As (default 0.7 of proof)."""
    diameter = float(entry["diameter"])
    modes = [key for key in ("preload_N", "torque_Nm", "proof_fraction") if entry.get(key) is not None]
    mode = entry.get("preload_mode")
    if mode:
        key = {"force": "preload_N", "preload_N": "preload_N", "torque": "torque_Nm",
               "torque_Nm": "torque_Nm", "proof": "proof_fraction",
               "proof_fraction": "proof_fraction"}.get(str(mode))
        if key is None:
            raise FastenerError("%s: preload_mode %r is not force, torque or proof"
                                % (FASTENER_ERROR, mode))
        modes = [key] if entry.get(key) is not None else []
    if len(modes) != 1:
        raise FastenerError("%s: give exactly one of preload_N, torque_Nm, proof_fraction "
                            "(got %s)" % (FASTENER_ERROR, ", ".join(modes) or "none"))
    key = modes[0]
    value = float(entry[key])
    if not value > 0:
        raise FastenerError("%s: %s must be > 0" % (FASTENER_ERROR, key))
    if key == "preload_N":
        return value, "preload_N"
    if key == "torque_Nm":
        factor = float(entry.get("nut_factor", DEFAULT_NUT_FACTOR))
        if not factor > 0:
            raise FastenerError("%s: nut_factor must be > 0" % FASTENER_ERROR)
        return value * 1000.0 / (factor * diameter), "torque_Nm, K=%g" % factor
    proof = entry.get("proof_MPa")
    if proof is None:
        raise FastenerError("%s: proof_fraction needs proof_MPa (the bolt material's "
                            "proof/yield strength)" % FASTENER_ERROR)
    area = stress_area(diameter, entry.get("pitch"))
    return value * float(proof) * area, "proof_fraction %g x %g MPa x As %.1f mm2" % (
        value, float(proof), area)


def normalize(entry, index=0):
    """The validated, defaulted fastener (a new dict); FastenerError (F001) otherwise."""
    if not is_fastener(entry):
        raise FastenerError("%s: bolts[%d] is not a fastener entry" % (FASTENER_ERROR, index))
    out = dict(entry)
    out["name"] = str(out.get("name") or "bolt_%d" % (index + 1))
    mode = str(out.get("mode") or "beam").lower()
    if mode not in MODES:
        raise FastenerError("%s: bolts[%d].mode %r is not beam or solid"
                            % (FASTENER_ERROR, index, out.get("mode")))
    out["mode"] = mode
    try:
        diameter = float(out["diameter"])
    except (KeyError, TypeError, ValueError):
        raise FastenerError("%s: bolts[%d].diameter is required (mm)" % (FASTENER_ERROR, index))
    if not diameter > 0:
        raise FastenerError("%s: bolts[%d].diameter must be > 0" % (FASTENER_ERROR, index))
    out["diameter"] = diameter
    if out.get("axis") is not None:
        out["axis"] = _unit(out["axis"], "bolts[%d].axis" % index)
        if out.get("position") is None:
            raise FastenerError("%s: bolts[%d] has an axis but no position (a point on the "
                                "axis)" % (FASTENER_ERROR, index))
        out["position"] = [float(v) for v in out["position"]]
        if len(out["position"]) != 3:
            raise FastenerError("%s: bolts[%d].position must be [x, y, z]" % (FASTENER_ERROR, index))
    elif out.get("axis_of") or (mode == "solid" and out.get("part")):
        out.setdefault("axis_of", out.get("part"))
    else:
        raise FastenerError("%s: bolts[%d] needs axis+position or axis_of (a part whose "
                            "cylinder axis is the bolt axis)" % (FASTENER_ERROR, index))
    if mode == "solid" and not out.get("part"):
        raise FastenerError("%s: bolts[%d] (solid) needs part, the bolt body in the model"
                            % (FASTENER_ERROR, index))
    washer = out.get("washer_diameter")
    out["washer_diameter"] = float(washer) if washer is not None else _nearest(WASHER_OD, diameter)
    if not out["washer_diameter"] > diameter:
        raise FastenerError("%s: bolts[%d].washer_diameter must exceed the shank diameter"
                            % (FASTENER_ERROR, index))
    hole = out.get("hole_diameter")
    out["hole_diameter"] = float(hole) if hole is not None else diameter * 1.125
    out["material"] = str(out.get("material") or DEFAULT_MATERIAL)
    parts = out.get("bearing_parts")
    out["bearing_parts"] = [str(p) for p in parts] if parts else []
    out["plane_tolerance_mm"] = float(out.get("plane_tolerance_mm", 0.05))
    preload, how = preload_of(out)
    out["preload_N"] = preload
    out["preload_basis"] = how
    return out


def problems(study):
    """Problems of the study's fasteners (empty when usable). Legacy rows are ignored."""
    found = []
    entries = (study or {}).get("bolts") or []
    if not isinstance(entries, list):
        return ["%s: bolts must be a list" % FASTENER_ERROR]
    active = []
    for index, entry in enumerate(entries):
        if not is_fastener(entry):
            continue
        try:
            active.append(normalize(entry, index))
        except FastenerError as exc:
            found.append(str(exc))
    if len(active) > 1:
        found.append("%s: only one fastener per study is supported in this release "
                     "(%d given); each bolt needs its own pretension section"
                     % (FASTENER_ERROR, len(active)))
    return found


def active_bolts(study):
    """Normalized fasteners of a study (raises FastenerError; at most one)."""
    bad = problems(study)
    if bad:
        raise FastenerError("; ".join(bad))
    return [normalize(entry, index)
            for index, entry in enumerate((study or {}).get("bolts") or [])
            if is_fastener(entry)]


def hand_calc(bolt):
    """Closed-form numbers a bolt must reproduce (the golden test's reference).

    shank_stress_MPa = F / (pi d^2 / 4) is the uniform stress in a solid shank away from
    the head and nut; bearing_pressure_MPa = F / annulus area (washer to hole)."""
    bolt = normalize(bolt) if "preload_basis" not in bolt else bolt
    force = bolt["preload_N"]
    area = shank_area(bolt["diameter"])
    return {"preload_N": force,
            "shank_area_mm2": area,
            "shank_stress_MPa": force / area,
            "stress_area_mm2": stress_area(bolt["diameter"], bolt.get("pitch")),
            "stress_on_As_MPa": force / stress_area(bolt["diameter"], bolt.get("pitch")),
            "bearing_area_mm2": washer_area(bolt["washer_diameter"], bolt["hole_diameter"]),
            "bearing_pressure_MPa": force / washer_area(bolt["washer_diameter"],
                                                        bolt["hole_diameter"])}


# ------------------------------------------------------------------ study -> job
def attach_to_job(job, study, materials=None):
    """Put the study's fasteners on a worker job (job["bolts"]) and make sure the bolt
    material is among the job's materials. No-op without fasteners.

    materials: {name: row} to take the bolt material from (the study's materials file,
    as the runner resolves the part materials); a missing row is P012."""
    bolts = active_bolts(study)
    if not bolts:
        return job
    job["bolts"] = bolts
    have = job.setdefault("materials", {})
    for bolt in bolts:
        name = bolt["material"]
        if name in have:
            continue
        row = (materials or {}).get(name)
        if row is None:
            raise FastenerError("P012: bolt %s uses material %r, which is not in the study's "
                                "materials file" % (bolt["name"], name))
        have[name] = dict(row)
    return job


def attach_study_bolts(job, study, base_dir):
    """job["bolts"] for a study (called by core.runner._job_from, so every job any
    process writes carries it: single variants, campaigns, convergence levels, and the
    result-signature job). A no-op without fasteners.

    The bolt material row is read from the study's materials file (next to the model, as
    the runner resolves the part materials) when no part already uses it; P012 when
    missing."""
    if not any(is_fastener(item) for item in ((study or {}).get("bolts") or [])):
        return job
    rows = {}
    for bolt in active_bolts(study):
        if bolt["material"] not in (job.get("materials") or {}):
            rows.update(_material_rows(study, base_dir, bolt))
    return attach_to_job(job, study, rows)


def _material_rows(study, base_dir, bolt):
    from pathlib import Path
    from . import materials as materials_mod
    path = Path(base_dir) / (study.get("materials_file") or "materials.csv")
    if not path.is_file():
        raise FastenerError("P012: materials file %r not found for bolt %s"
                            % (str(path), bolt["name"]))
    axis = ((study.get("material") or {}).get("axis") or "global")
    lookup = materials_mod.lookup(materials_mod.import_csv(path, axis=axis))
    row = lookup.get(bolt["material"])
    if row is None:
        raise FastenerError("P012: bolt %s uses material %r, which is not in %s; available: %s"
                            % (bolt["name"], bolt["material"], path.name,
                               ", ".join(sorted(lookup)) or "none"))
    return {bolt["material"]: dict(row)}


# ------------------------------------------------------------------ geometry (FreeCAD)
def axis_from_object(obj):
    """(point on axis, unit axis) of the largest cylindrical face of a FreeCAD object.

    point = the face's centre projected to the middle of the part along the axis."""
    from . import parts as parts_mod
    shape = getattr(obj, "Shape", obj)
    faces = parts_mod.cylinder_faces(shape)
    direction = parts_mod.main_cylinder_axis(faces)
    if direction is None:
        raise FastenerError("%s: part has no cylindrical face to take the bolt axis from"
                            % FASTENER_ERROR)
    best = None
    for face in shape.Faces:
        surface = getattr(face, "Surface", None)
        if "Cylinder" not in type(surface).__name__:
            continue
        axis = surface.Axis
        if abs(_dot([axis.x, axis.y, axis.z], direction)) < 0.999:
            continue
        if best is None or face.Area > best.Area:
            best = face
    centre = best.Surface.Center
    box = shape.BoundBox
    middle = [0.5 * (box.XMin + box.XMax), 0.5 * (box.YMin + box.YMax),
              0.5 * (box.ZMin + box.ZMax)]
    base = [centre.x, centre.y, centre.z]
    along = _dot([m - b for m, b in zip(middle, base)], direction)
    return [b + along * d for b, d in zip(base, direction)], list(direction)


def bolt_body_shape(diameter, grip_length, head_height=None, head_diameter=None,
                    nut=True, nut_height=None, nut_diameter=None, stick_out=0.0,
                    point=(0.0, 0.0, 0.0), axis=(0.0, 0.0, 1.0), head_shape="round"):
    """One FUSED solid: head + shank (+ nut) of a bolt, along `axis` from `point`.

    The head bearing face is at `point`; the head extends against the axis, the shank
    runs `grip_length` along it to the nut bearing face, the nut (if any) extends
    `nut_height` beyond, then `stick_out` of bare shank. Fusing head, shank and nut
    gives ONE continuous mesh (the T-025/T-028 two-cylinder compound left duplicate
    interface nodes, and its section cut read 0 N). head_shape 'round' (diameter
    head_diameter) or 'hex' (across flats head_diameter).
    Defaults follow ISO 4017 / ISO 4032 / ISO 7089 by nominal diameter."""
    import FreeCAD
    import Part
    d = float(diameter)
    axis = _unit(axis)
    head_height = float(head_height) if head_height else _nearest(HEAD_HEIGHT, d)
    head_diameter = float(head_diameter) if head_diameter else _nearest(WASHER_OD, d)
    nut_height = float(nut_height) if nut_height else _nearest(NUT_HEIGHT, d)
    nut_diameter = float(nut_diameter) if nut_diameter else head_diameter
    if not grip_length > 0:
        raise FastenerError("%s: grip_length must be > 0" % FASTENER_ERROR)
    base = FreeCAD.Vector(*point)
    vec = FreeCAD.Vector(*axis)

    def at(t):
        return base + vec * t

    def prism(across, height, start, shape):
        if shape == "hex":
            # regular hexagon, 'across' = across flats; circumradius = across / sqrt(3)
            radius = across / math.sqrt(3.0)
            ref = perpendicular(axis)
            other = [axis[1] * ref[2] - axis[2] * ref[1], axis[2] * ref[0] - axis[0] * ref[2],
                     axis[0] * ref[1] - axis[1] * ref[0]]
            pts = []
            for k in range(7):
                ang = math.radians(60.0 * (k % 6))
                pts.append(at(start) + FreeCAD.Vector(*[radius * (math.cos(ang) * r + math.sin(ang) * o)
                                                        for r, o in zip(ref, other)]))
            face = Part.Face(Part.makePolygon(pts))
            return face.extrude(vec * height)
        return Part.makeCylinder(across / 2.0, height, at(start), vec)

    head = prism(head_diameter, head_height, -head_height, head_shape)
    shank_length = float(grip_length) + (nut_height if nut else 0.0) + float(stick_out)
    shank = Part.makeCylinder(d / 2.0, shank_length, at(0.0), vec)
    solid = head.fuse(shank)
    if nut:
        solid = solid.fuse(prism(nut_diameter, nut_height, float(grip_length),
                                 "round" if head_shape != "hex" else "hex"))
    solid = solid.removeSplitter()
    if len(solid.Solids) != 1:
        raise FastenerError("%s: the bolt body is not one solid (%d)"
                            % (FASTENER_ERROR, len(solid.Solids)))
    return solid


def add_bolt_body(doc, name, **spec):
    """Add the bolt body as a Part::Feature `name` to a FreeCAD document; returns it."""
    shape = bolt_body_shape(**spec)
    obj = doc.addObject("Part::Feature", name)
    obj.Shape = shape
    doc.recompute()
    return obj


# ------------------------------------------------------------------ mesh (duck typed)
def _coords(mesh, nid):
    node = mesh.nodes[nid]
    return (node.x, node.y, node.z)


def axial(point, axis, xyz):
    """(t, r): the position of xyz along the axis from point, and its distance to the axis."""
    rel = [c - p for c, p in zip(xyz, point)]
    t = _dot(rel, axis)
    perp = [r - t * a for r, a in zip(rel, axis)]
    return t, math.sqrt(_dot(perp, perp))


def bearing_nodes(mesh, candidates, point, axis, radius, plane_tolerance=0.05, planes=None):
    """({head nodes}, {nut nodes}, t_head, t_nut) on the two bearing planes.

    candidates: node ids of the bearing parts. A node is a bearing candidate when it lies
    within `radius` of the axis. The head plane is the smallest axial position t of the
    candidates, the nut plane the largest (or `planes` = (t_head, t_nut) given); the
    sets are the candidates within plane_tolerance of each plane."""
    axis = _unit(axis)
    near = []
    for nid in candidates:
        t, r = axial(point, axis, _coords(mesh, nid))
        if r <= radius + plane_tolerance:
            near.append((t, nid))
    if not near:
        return set(), set(), None, None
    if planes is None:
        t_head = min(t for t, _ in near)
        t_nut = max(t for t, _ in near)
    else:
        t_head, t_nut = float(planes[0]), float(planes[1])
    head = {nid for t, nid in near if abs(t - t_head) <= plane_tolerance}
    nut = {nid for t, nid in near if abs(t - t_nut) <= plane_tolerance}
    return head, nut, t_head, t_nut


def beam_bolt_cards(mesh, bolt, point, axis, t_head, t_nut, head, nut, preload,
                    section_diameter=None):
    """(beam_bolt, beam_nodes) for core.deck: a B31 between the bearing planes plus the
    two distributing couplings, in the deck format (see worker._build_beam_bolt)."""
    axis = _unit(axis)
    control = CONTROL_NODE
    first, second, knot_top, knot_bot = control + 1, control + 2, control + 3, control + 4
    if mesh.nodes and max(mesh.nodes) >= control:
        raise FastenerError("%s: mesh node ids collide with the beam bolt control nodes"
                            % FASTENER_ERROR)

    def on_axis(t):
        return tuple(p + t * a for p, a in zip(point, axis))

    mesh.add_node_set("BEAR_TOP", nut)
    mesh.add_node_set("BEAR_BOT", head)
    beam_nodes = {control: on_axis(0.5 * (t_head + t_nut)),
                  first: on_axis(t_head), second: on_axis(t_nut),
                  knot_top: on_axis(t_nut), knot_bot: on_axis(t_head)}
    diameter = float(section_diameter or bolt["diameter"])
    base = max([9000] + list(mesh.elements)) + 1      # above every mesh element id
    beam_bolt = {
        "element": base, "element_top": base + 1, "element_bot": base + 2,
        "nodes": [first, second], "knots": [knot_top, knot_bot],
        "control": control, "set_top": "BEAR_TOP", "set_bot": "BEAR_BOT",
        "section_type": "CIRC", "section": [diameter / 2.0],
        "direction": perpendicular(axis), "axis": list(axis),
        "preload_N": float(preload), "material": bolt.get("material"),
    }
    return beam_bolt, beam_nodes


def split_cut(mesh, element_ids, point, axis, t_cut, preload, control=CONTROL_NODE,
              set_name="BOLT_CUT_B"):
    """Cut the solid bolt body at axial position t_cut and return the pretension MPCs.

    Elements are classified by centroid (mean of the four tet corner nodes, nodes[:4]:
    C3D4 and C3D10 only; any other element type is refused, see TET_TYPES): side A has t < t_cut,
    side B t >= t_cut (t along the axis, head -> nut). Every node shared by an A and a B
    element is duplicated; the B elements take the copies, so the shank is physically cut
    (the mesh is edited in place: nodes, elements, node sets, and the node set `set_name`
    of the copies). The two sides are then tied by the MPCs written by core.deck
    (*EQUATION u_B - u_A = -n u_c per pair, u_c the first DOF of the control node; a force of
    `preload` on that DOF is the force through the cut by construction).

    Why not *PRE-TENSION SECTION, SURFACE=: CalculiX needs a planar-ish cut surface; with
    the jagged element-face cut of an unstructured tet mesh it read 37.9 kN for a 20.2 kN
    preload and left the shank at ~12 MPa (evidence/T-255/design.md, section 4).

    Returns (split_bolt dict for deck.build, n_A, n_B)."""
    from .deck import Element, Node
    axis = _unit(axis)
    side = {}
    unsupported = sorted({mesh.elements[eid].type for eid in element_ids} - set(TET_TYPES))
    if unsupported:
        raise FastenerError("%s: the solid bolt cut supports tetrahedral bolt meshes only "
                            "(C3D4, C3D10); the bolt body contains %s. nodes[:4] are the tet "
                            "corners only for those types"
                            % (FASTENER_ERROR, ", ".join(unsupported)))
    for eid in element_ids:
        element = mesh.elements[eid]
        corner = element.nodes[:4]
        t = sum(axial(point, axis, _coords(mesh, nid))[0] for nid in corner) / 4.0
        side[eid] = t < t_cut
    a_nodes, b_nodes = set(), set()
    for eid, is_a in side.items():
        (a_nodes if is_a else b_nodes).update(mesh.elements[eid].nodes)
    shared = sorted(a_nodes & b_nodes)
    if not shared:
        raise FastenerError("%s: the cut at t=%g mm does not cross the bolt body"
                            % (FASTENER_ERROR, t_cut))
    if mesh.nodes and max(mesh.nodes) >= control:
        raise FastenerError("%s: mesh node ids collide with the bolt control node"
                            % FASTENER_ERROR)
    first = max(mesh.nodes) + 1
    copy_of = {old: first + k for k, old in enumerate(shared)}
    for old, new in copy_of.items():
        node = mesh.nodes[old]
        mesh.nodes[new] = Node(new, node.x, node.y, node.z)
    for eid, is_a in side.items():
        if not is_a:
            element = mesh.elements[eid]
            mesh.elements[eid] = Element(eid, element.type,
                                         tuple(copy_of.get(n, n) for n in element.nodes))
    for name in list(mesh.node_sets):
        members = mesh.node_sets[name]
        extra = {copy_of[n] for n in members if n in copy_of}
        if extra:
            members.update(extra)
    mesh.add_node_set(set_name, copy_of.values())
    split = {"control": int(control), "pairs": [[old, copy_of[old]] for old in shared],
             "axis": list(axis), "preload_N": float(preload), "set_b": set_name,
             "t_cut_mm": float(t_cut)}
    return split, sum(1 for v in side.values() if v), sum(1 for v in side.values() if not v)


__all__ = ["FastenerError", "normalize", "problems", "active_bolts", "is_fastener",
           "preload_of", "stress_area", "shank_area", "washer_area", "hand_calc",
           "attach_to_job", "attach_study_bolts", "axis_from_object", "bolt_body_shape",
           "add_bolt_body", "bearing_nodes", "beam_bolt_cards", "split_cut",
           "perpendicular", "axial", "DEFAULT_MATERIAL", "FASTENER_ERROR"]
