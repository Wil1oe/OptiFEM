"""T-251 (G-016): analytic cases for orthotropic decks on CalculiX 2.21.

Shared by tests/integration/test_orthotropic_ccx.py and the T-251 evidence
script. Every deck is written by core.deck (the production writer) and
solved by core.solve (the production ccx call).

(a) tension_case: a box of C3D8 or C3D10 (6 Kuhn tets per cube) elements,
    symmetry planes x=0/y=0/z=0, a prescribed end displacement along one
    global axis: the stress is exactly uniaxial, so the reaction gives the
    modulus along that axis and the lateral displacements the Poisson
    ratios, for any element order.
(b, c) tube cases: a CAD tube (FreeCAD Part) meshed by core.mesh (gmsh, order
    2), fixed at one end, a transverse tip load at the other; the material
    axis is resolved by core.parts exactly as the worker does it.

The tube solves are guarded: core.runner.memory_guard (T-223) on the real
/proc/meminfo must admit one run of the tube's mesh before ccx starts.
"""

import math
import shutil
import tempfile
from pathlib import Path

from OptiFEM.core import deck as deck_mod
from OptiFEM.core import extract, parts as parts_mod, solve

# T-251 hub defaults (Bamboo_Moso (orthotropic)).
BAMBOO = {"E1": 12000.0, "E2": 1000.0, "E3": 1000.0, "nu12": 0.30, "nu13": 0.30,
          "nu23": 0.40, "G12": 800.0, "G13": 800.0, "G23": 300.0,
          "density": 6.3e-10}


# ------------------------------------------------------------------ box mesh
def _corner_id(i, j, k, nx, ny):
    return 1 + i + (nx + 1) * (j + (ny + 1) * k)


def box_mesh(nx, ny, nz, dx, dy, dz, etype="C3D8"):
    """A structured box [0, nx*dx] x [0, ny*dy] x [0, nz*dz] with node sets
    X0, Y0, Z0 (symmetry planes) and XL, YL, ZL (far faces)."""
    nodes = {}
    for k in range(nz + 1):
        for j in range(ny + 1):
            for i in range(nx + 1):
                nid = _corner_id(i, j, k, nx, ny)
                nodes[nid] = deck_mod.Node(nid, i * dx, j * dy, k * dz)
    elements = {}
    mids = {}

    def mid(a, b):
        key = (min(a, b), max(a, b))
        if key not in mids:
            nid = max(nodes) + 1
            pa, pb = nodes[a], nodes[b]
            nodes[nid] = deck_mod.Node(nid, (pa.x + pb.x) / 2, (pa.y + pb.y) / 2,
                                       (pa.z + pb.z) / 2)
            mids[key] = nid
        return mids[key]

    def volume(ids):
        p = [nodes[n] for n in ids[:4]]
        a = (p[1].x - p[0].x, p[1].y - p[0].y, p[1].z - p[0].z)
        b = (p[2].x - p[0].x, p[2].y - p[0].y, p[2].z - p[0].z)
        c = (p[3].x - p[0].x, p[3].y - p[0].y, p[3].z - p[0].z)
        return (a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0])
                + a[2] * (b[0] * c[1] - b[1] * c[0]))

    eid = 0
    for k in range(nz):
        for j in range(ny):
            for i in range(nx):
                c = [_corner_id(i + a, j + b, k + d, nx, ny)
                     for d, b, a in ((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0),
                                     (1, 0, 0), (1, 0, 1), (1, 1, 1), (1, 1, 0))]
                if etype == "C3D8":
                    eid += 1
                    elements[eid] = deck_mod.Element(eid, "C3D8", tuple(c))
                    continue
                # Kuhn: six tets around the diagonal c[0]-c[6].
                for path in ((1, 2), (1, 5), (3, 2), (3, 7), (4, 5), (4, 7)):
                    tet = [c[0], c[path[0]], c[path[1]], c[6]]
                    if volume(tet) < 0:
                        tet[1], tet[2] = tet[2], tet[1]
                    a, b, cc, d = tet
                    ids = (a, b, cc, d, mid(a, b), mid(b, cc), mid(cc, a),
                           mid(a, d), mid(b, d), mid(cc, d))
                    eid += 1
                    elements[eid] = deck_mod.Element(eid, "C3D10", ids)
    mesh = deck_mod.Mesh(nodes, elements)
    lx, ly, lz = nx * dx, ny * dy, nz * dz
    tol = 1e-9
    for name, test in (("X0", lambda n: abs(n.x) < tol), ("Y0", lambda n: abs(n.y) < tol),
                       ("Z0", lambda n: abs(n.z) < tol),
                       ("XL", lambda n: abs(n.x - lx) < tol),
                       ("YL", lambda n: abs(n.y - ly) < tol),
                       ("ZL", lambda n: abs(n.z - lz) < tol)):
        mesh.add_node_set(name, [n.id for n in nodes.values() if test(n)])
    mesh.add_element_set("BAR", elements)
    return mesh, (lx, ly, lz)


def _totals(dat_text, set_name):
    """Total reaction of one node set from ccx's .dat (NODE PRINT TOTALS)."""
    lines = dat_text.splitlines()
    for index, line in enumerate(lines):
        low = line.lower()
        if "total" in low and "set " + set_name.lower() in low:
            for raw in lines[index + 1:index + 6]:
                tokens = raw.split()
                if len(tokens) < 3:
                    continue
                try:
                    return [float(value) for value in tokens[:3]]
                except ValueError:
                    continue
    raise AssertionError("no totals for set %s in the .dat" % set_name)


def run_deck(text, workdir, name="job"):
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    inp = workdir / (name + ".inp")
    inp.write_text(text, encoding="utf-8")
    result = solve.run(inp, workdir, timeout=900, threads=1)
    if not result.ok:
        raise AssertionError("ccx exit %s: %s" % (result.returncode,
                                                   (result.diagnostic or "")[-800:]))
    frd = extract.parse_frd(result.frd)
    disp = frd.get("displacements") or {}
    dat = Path(result.dat).read_text(encoding="utf-8", errors="replace")
    return disp, dat


def tension_case(load_axis, workdir, etype="C3D8", grid=(1, 1, 1),
                 direction=None, props=None, strain=1e-3):
    """Uniaxial strain-controlled tension along global `load_axis` (0..2).

    `direction` = the material axis 1 ('axis' kind; None = global). Returns
    {"E": modulus along the load axis, "nu": {axis: -eps_axis / eps_load}}."""
    props = dict(props or BAMBOO)
    nx, ny, nz = grid
    mesh, lengths = box_mesh(nx, ny, nz, 1.0, 1.0, 1.0, etype)
    names = ("X", "Y", "Z")
    far = names[load_axis] + "L"
    delta = strain * lengths[load_axis]
    boundaries = [{"node_set": "X0", "dof": "ux"}, {"node_set": "Y0", "dof": "uy"},
                  {"node_set": "Z0", "dof": "uz"},
                  {"node_set": far, "dof": "u" + names[load_axis].lower(),
                   "value": delta}]
    study = {"title": "T-251 tension", "materials": {"BAMBOO": props},
             "part_materials": {"BAR": "BAMBOO"},
             "steps": [{"boundaries": boundaries, "loads": []}]}
    if direction is not None:
        study["part_orientations"] = {"BAR": direction}
    text = deck_mod.build(study, mesh=mesh)
    disp, dat = run_deck(text, workdir)
    force = _totals(dat, far)[load_axis]
    area = 1.0
    for axis in range(3):
        if axis != load_axis:
            area *= lengths[axis]
    eps = delta / lengths[load_axis]
    out = {"E": (force / area) / eps, "nu": {}, "deck": text}
    for axis in range(3):
        if axis == load_axis:
            continue
        far_nodes = mesh.node_sets[names[axis] + "L"]
        values = [disp[nid][axis] for nid in far_nodes]
        eps_lat = (sum(values) / len(values)) / lengths[axis]
        out["nu"][axis] = -eps_lat / eps
    return out


# ------------------------------------------------------------------ tube
def rotation_from_x(axis):
    """3x3 rotation taking global X to unit `axis` (Rodrigues)."""
    a = parts_mod.canonical_direction(axis) if axis is not None else [1.0, 0.0, 0.0]
    x = [1.0, 0.0, 0.0]
    v = [x[1] * a[2] - x[2] * a[1], x[2] * a[0] - x[0] * a[2], x[0] * a[1] - x[1] * a[0]]
    s = math.sqrt(sum(c * c for c in v))
    c = sum(p * q for p, q in zip(x, a))
    if s < 1e-12:
        return [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    k = [[0.0, -v[2], v[1]], [v[2], 0.0, -v[0]], [-v[1], v[0], 0.0]]
    k2 = [[sum(k[i][m] * k[m][j] for m in range(3)) for j in range(3)] for i in range(3)]
    factor = (1 - c) / (s * s)
    return [[(1.0 if i == j else 0.0) + k[i][j] + factor * k2[i][j] for j in range(3)]
            for i in range(3)]


def _apply(rot, vec):
    return [sum(rot[i][j] * vec[j] for j in range(3)) for i in range(3)]


def tube_doc(name, axis, outer_d, inner_d, length):
    """A FreeCAD document with one tube solid along `axis` from the origin."""
    import FreeCAD
    import Part
    doc = FreeCAD.newDocument(name)
    direction = FreeCAD.Vector(*parts_mod.canonical_direction(axis))
    origin = FreeCAD.Vector(0, 0, 0)
    outer = Part.makeCylinder(outer_d / 2.0, length, origin, direction)
    inner = Part.makeCylinder(inner_d / 2.0, length, origin, direction)
    obj = doc.addObject("Part::Feature", "Tube")
    obj.Shape = outer.cut(inner)
    doc.recompute()
    return doc, obj


def tube_memory_guard(volume_mm3, size, order=2):
    """T-223 launch guard on the real meminfo for one run of this mesh."""
    from OptiFEM.core import runner
    return runner.memory_guard({"mesh": {"size": size, "order": order}}, 1,
                               volume_mm3=volume_mm3)


def tube_case(workdir, axis=(1.0, 0.0, 0.0), material_axis=None, props=None,
              outer_d=40.0, inner_d=30.0, length=400.0, size=4.0, load=100.0):
    """Cantilever tube: root fixed, transverse tip load; returns the tip
    deflection along the load and the resolved material direction."""
    from OptiFEM.core import mesh as mesh_mod
    import FreeCAD
    props = dict(props or BAMBOO)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    rot = rotation_from_x(axis)
    a = _apply(rot, [1.0, 0.0, 0.0])
    load_dir = _apply(rot, [0.0, 0.0, 1.0])
    volume = math.pi / 4.0 * (outer_d ** 2 - inner_d ** 2) * length
    tube_memory_guard(volume, size)
    doc, obj = tube_doc("t251tube%d" % abs(hash(tuple(round(v, 6) for v in a))),
                        a, outer_d, inner_d, length)
    try:
        refs = parts_mod.list_solids(doc)
        report = mesh_mod.mesh(doc, refs, {"size": size, "order": 2}, workdir / "mesh")
        mesh = report.mesh
        orientations = {}
        if material_axis is not None:
            axes = {"Tube": parts_mod.normalize_material_axis(material_axis, "Tube")}
            orientations = parts_mod.resolve_part_axes(axes, {"Tube": obj})
    finally:
        FreeCAD.closeDocument(doc.Name)
    tol = 1e-3
    root, tip = [], []
    for node in mesh.nodes.values():
        s = node.x * a[0] + node.y * a[1] + node.z * a[2]
        if abs(s) < tol:
            root.append(node.id)
        elif abs(s - length) < tol:
            tip.append(node.id)
    mesh.add_node_set("ROOT", root)
    mesh.add_node_set("TIP", tip)
    part = next(name for name in mesh.element_sets if name not in ("EALL",))
    study = {"title": "T-251 tube", "materials": {"BAMBOO": props},
             "part_materials": {part: "BAMBOO"},
             "part_orientations": {part: orientations.get("Tube")} if orientations else {},
             "steps": [{"boundaries": [{"node_set": "ROOT", "dof": ["ux", "uy", "uz"]}],
                        "loads": [{"node_set": "TIP", "magnitude": load,
                                   "direction": load_dir}]}]}
    text = deck_mod.build(study, mesh=mesh)
    disp, _dat = run_deck(text, workdir)
    values = [sum(disp[nid][i] * load_dir[i] for i in range(3)) for nid in tip]
    return {"tip": sum(values) / len(values), "direction": orientations.get("Tube"),
            "axis": a, "elements": len(mesh.elements), "nodes": len(mesh.nodes),
            "deck": text}


def timoshenko_tip(load, length, outer_d, inner_d, e_axial, g_shear):
    """PL^3/(3EI) + PL/(kGA), k of a thick tube (Cowper, nu 0.3)."""
    ro, ri = outer_d / 2.0, inner_d / 2.0
    inertia = math.pi / 4.0 * (ro ** 4 - ri ** 4)
    area = math.pi * (ro ** 2 - ri ** 2)
    m = ri / ro
    nu = 0.3
    kappa = (6 * (1 + nu) * (1 + m * m) ** 2 /
             ((7 + 6 * nu) * (1 + m * m) ** 2 + (20 + 12 * nu) * m * m))
    bending = load * length ** 3 / (3.0 * e_axial * inertia)
    shear = load * length / (kappa * g_shear * area)
    return bending + shear, bending, shear


def scratch(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix))


def cleanup(path):
    shutil.rmtree(path, ignore_errors=True)
