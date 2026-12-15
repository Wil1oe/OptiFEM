"""Gmsh-based mesh generation and Gmsh 2.2 ASCII import."""

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from OptiFEM.core import deck, mesh_settings


class MeshError(RuntimeError):
    pass


@dataclass
class MeshReport:
    ok: bool
    path: str
    mesh: object
    messages: list
    order: int = 2
    fallback_reason: str = ""
    # T-230: what was asked for and what was meshed, never silently changed.
    requested_order: int = 0
    size: float = 0.0
    requested_size: float = 0.0
    fallback_detail: str = ""
    gmsh_options: list = field(default_factory=list)
    attempts: list = field(default_factory=list)
    part_orders: dict = field(default_factory=dict)
    # T-246 (G-138): order-2 only - per part "curved" or "straight-sided",
    # the note of a straight-sided fallback, and the C3D10 Jacobian check.
    part_high_order: dict = field(default_factory=dict)
    part_notes: dict = field(default_factory=dict)
    part_quality: dict = field(default_factory=dict)

    def result_metadata(self):
        data = {
            "nodes": len(self.mesh.nodes),
            "elements": len(self.mesh.elements),
            "mesh_order": self.order,
            "mesh_order_requested": self.requested_order or self.order,
            "mesh_size": self.size or None,
            "mesh_size_requested": self.requested_size or None,
            "fallback_reason": self.fallback_reason,
            "fallback_detail": self.fallback_detail,
            "gmsh_options": list(self.gmsh_options),
            "mesh_attempts": [dict(item) for item in self.attempts],
            "part_orders": dict(self.part_orders),
        }
        if self.part_high_order:
            # Order 2 only, so an order-1 result.json is unchanged.
            data["high_order"] = dict(self.part_high_order)
            data["part_notes"] = dict(self.part_notes)
            data["part_quality"] = {name: dict(value) for name, value
                                    in self.part_quality.items()}
        return data


TYPE_MAP = {4: "C3D4", 5: "C3D8", 6: "C3D6", 11: "C3D10", 17: "C3D20"}

# T-230 (G-100): gmsh and CalculiX number the last two mid-edge nodes of the
# 10-node tetrahedron differently (0-based, corners 0..3):
#   gmsh "Tetrahedron10" (gmsh reference manual, node ordering; checked on a
#   gmsh 4.13.1 order-2 mesh, evidence T-230): 4=(0,1) 5=(1,2) 6=(2,0)
#   7=(3,0) 8=(3,2) 9=(3,1)
#   CalculiX C3D10 (Abaqus convention, 1-based 5..10 on 1-2, 2-3, 3-1, 1-4,
#   2-4, 3-4): 4=(0,1) 5=(1,2) 6=(2,0) 7=(0,3) 8=(1,3) 9=(2,3)
# OptiFEM holds every element in the solver's (CalculiX) order; parse_msh is
# the only place the gmsh order is converted. VTK's quadratic tetra uses the
# CalculiX order too. ccx_index = GMSH_TO_CCX[type][i] gives the gmsh index.
GMSH_TO_CCX = {11: (0, 1, 2, 3, 4, 5, 6, 7, 9, 8)}

# The geo options OptiFEM writes for each order (recorded in the result).
# Order 2 is first meshed with curved (geometry-following) mid-edge nodes and
# gmsh's high-order optimisation (2 = elastic + optimisation, gmsh's default
# thresholds: scaled Jacobian 0.1 .. 2). These options are unchanged since
# T-230, so a curved mesh that was valid before is the same mesh (T-246).
ORDER2_OPTIONS = ("Mesh.HighOrderOptimize = 2;",)
# T-246 (G-138): the per-part fallback when the curved mesh of a part has
# inverted elements (or gmsh reports its optimisation failed): mid-edge nodes
# on the straight edges, so every C3D10 is valid when its corner tet is.
STRAIGHT_OPTIONS = ("Mesh.SecondOrderLinear = 1;", "Mesh.HighOrderOptimize = 0;")
CURVED = "curved"
STRAIGHT = "straight-sided"
STRAIGHT_NOTE = "straight-sided C3D10 (curved high-order elements inverted)"
STRAIGHT_NOTE_GMSH = "straight-sided C3D10 (gmsh high-order optimisation failed)"


def gmsh_to_ccx(gmsh_type, conn):
    """Connectivity of one gmsh element in the CalculiX node order."""
    order = GMSH_TO_CCX.get(int(gmsh_type))
    conn = tuple(conn)
    if order is None:
        return conn
    return tuple(conn[index] for index in order)


def gmsh_command(gmsh, geo_path, order=1):
    """The gmsh command line for one geo.

    The geo meshes and saves itself ("Mesh 3;" + "Save"). Order 1 keeps the
    historical "-3" (gmsh then meshes a second time and writes an unused
    <geo>.msh; the saved mesh is the first one), so order-1 meshes stay
    byte-identical. Order 2 uses "-" (parse the geo, then exit): the second,
    discarded order-2 mesh was what failed for G-138 - its high-order
    optimisation does not repeat exactly, and its error set gmsh's exit code
    although the saved first mesh was valid (T-246)."""
    if int(order) >= 2:
        return [str(gmsh), Path(geo_path).name, "-format", "msh2", "-"]
    return [str(gmsh), Path(geo_path).name, "-format", "msh2", "-3"]


def mesh(doc, parts, settings, out):
    import Part

    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    gmsh = shutil.which(settings.get("gmsh", "gmsh"))
    if not gmsh:
        raise MeshError("gmsh not found")
    objects = []
    for part in parts:
        obj = part.object if hasattr(part, "object") else doc.getObject(str(part))
        if obj is not None and hasattr(obj, "Shape"):
            objects.append(obj)
    if not objects:
        raise MeshError("no solids to mesh")
    # T-222: missing keys take the study default (mesh_settings), the same
    # value the runner sends for a study without a mesh key.
    size = float(settings.get("size", mesh_settings.DEFAULT_SIZE_MM))
    requested_order = 2 if int(settings.get("order", mesh_settings.DEFAULT_ORDER)) >= 2 else 1
    part_meshes = {}
    reports = {}
    for obj in objects:
        mesh_data, info = _mesh_single(Part, gmsh, obj, out, obj.Name,
                                       size, requested_order)
        part_meshes[obj.Name] = mesh_data
        reports[obj.Name] = info
    merged = merge_part_meshes(part_meshes)
    return _aggregate(merged, str(out), reports, size, requested_order)


def _aggregate(merged, path, reports, size, requested_order):
    """One MeshReport for all parts: the lowest order any part ran, every
    fallback reason, and every attempt (T-230: nothing is silent)."""
    orders = [info["order"] for info in reports.values()] or [requested_order]
    reasons = sorted(set(info["fallback_reason"] for info in reports.values()
                         if info["fallback_reason"]))
    details = ["%s: %s" % (name, info["fallback_detail"])
               for name, info in sorted(reports.items()) if info["fallback_detail"]]
    sizes = [info["size"] for info in reports.values()]
    attempts = []
    for name, info in sorted(reports.items()):
        for attempt in info["attempts"]:
            attempts.append(dict(attempt, part=name))
    options = []
    for info in reports.values():
        for option in info["options"]:
            if option not in options:
                options.append(option)
    messages = []
    if min(orders) != requested_order:
        messages.append("order %d requested; meshed order %d: %s"
                        % (requested_order, min(orders), "; ".join(reasons)))
    notes = {name: info["note"] for name, info in sorted(reports.items())
             if info.get("note")}
    for name, note in notes.items():
        # T-246: a straight-sided part is never silent (worker.log).
        messages.append("%s: %s" % (name, note))
    return MeshReport(True, path, merged, messages, order=min(orders),
                      fallback_reason="; ".join(reasons),
                      requested_order=requested_order,
                      size=min(sizes) if sizes else size, requested_size=size,
                      fallback_detail="; ".join(details), gmsh_options=options,
                      attempts=attempts,
                      part_orders={name: info["order"]
                                   for name, info in sorted(reports.items())},
                      part_high_order={name: info["high_order"]
                                       for name, info in sorted(reports.items())
                                       if info.get("high_order")},
                      part_notes=notes,
                      part_quality={name: info["quality"]
                                    for name, info in sorted(reports.items())
                                    if info.get("quality")})


def geo_lines(step_name, msh_name, size, order, straight=False):
    """The exact geo OptiFEM writes for one part (also used by tests).
    straight=True is the order-2 straight-sided fallback (T-246)."""
    geo = [
        'Merge "%s";' % step_name,
        "Mesh.CharacteristicLengthMax = %s;" % size,
        "Mesh.CharacteristicLengthMin = %s;" % (size / 4.0),
        "Mesh.ElementOrder = %d;" % order,
        "Mesh.Optimize = 1;",
    ]
    if order >= 2:
        geo.extend(STRAIGHT_OPTIONS if straight else ORDER2_OPTIONS)
    geo.extend(["Mesh.Algorithm3D = 1;", "Mesh 3;", 'Save "%s";' % msh_name])
    return geo


def _mesh_single(Part, gmsh, obj, out, name, size, requested_order):
    """Mesh one part; returns (mesh, info) with the order and size actually
    meshed and every attempt with its options.

    Order 1: one gmsh run and the Jacobian check (unchanged). Order 2
    (T-246, G-138): curved C3D10 with gmsh's high-order optimisation; when a
    part's curved mesh has inverted elements (own Jacobian check) or gmsh
    reports an error, that part is re-meshed with straight-sided C3D10 and a
    note is recorded; when that also fails the run fails naming the part and
    the measure. The element order is never changed."""
    step_path = out / (name + ".step")
    Part.export([obj], str(step_path))
    if requested_order >= 2:
        return _mesh_order2(gmsh, out, name, step_path, size)
    attempt_order = 1
    record = []
    geo_path = out / ("%s_order%d.geo" % (name, attempt_order))
    msh_path = out / (name + ".msh")
    if msh_path.exists():
        msh_path.unlink()
    geo = geo_lines(step_path.name, msh_path.name, size, attempt_order)
    geo_path.write_text(chr(10).join(geo) + chr(10), encoding="utf-8")
    options = [line for line in geo if line.startswith("Mesh.")]
    proc = subprocess.run(gmsh_command(gmsh, geo_path), cwd=str(out),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0 or not msh_path.is_file():
        raise MeshError("gmsh failed for %s: %s" % (name, proc.stderr or proc.stdout))
    mesh_data = parse_msh(msh_path)
    check_quality(mesh_data, size)
    record.append({"order": attempt_order, "size": size,
                   "options": options, "ok": True, "error": ""})
    return mesh_data, {"order": attempt_order, "size": size,
                       "fallback_reason": "", "fallback_detail": "",
                       "options": options, "attempts": record}


def gmsh_errors(text, limit=3):
    """The distinct 'Error' lines of a gmsh log (summary lines dropped)."""
    found = []
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line.startswith("Error"):
            continue
        message = line.split(":", 1)[1].strip() if ":" in line else line
        if (not message or message.startswith("---") or "error summary" in message
                or message.endswith(("warnings", "errors"))
                or message.startswith("Check the full log")):
            continue
        if message not in found:
            found.append(message)
    return found[:limit]


def _mesh_order2(gmsh, out, name, step_path, size):
    """T-246: curved C3D10 first, then the straight-sided fallback."""
    import time
    msh_path = out / (name + ".msh")
    record = []
    failures = []
    for kind in (CURVED, STRAIGHT):
        straight = kind == STRAIGHT
        geo_path = out / ("%s_order2%s.geo" % (name, "_straight" if straight else ""))
        if msh_path.exists():
            msh_path.unlink()
        geo = geo_lines(step_path.name, msh_path.name, size, 2, straight=straight)
        geo_path.write_text(chr(10).join(geo) + chr(10), encoding="utf-8")
        options = [line for line in geo if line.startswith("Mesh.")]
        started = time.time()
        proc = subprocess.run(gmsh_command(gmsh, geo_path, 2), cwd=str(out),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        seconds = round(time.time() - started, 3)
        log = "%s\n%s" % (proc.stdout or "", proc.stderr or "")
        errors = gmsh_errors(log)
        error = ""
        inverted = False
        quality = None
        mesh_data = None
        if not msh_path.is_file():
            error = "gmsh failed (exit %s, no mesh written): %s" % (
                proc.returncode, "; ".join(errors) or (proc.stderr or proc.stdout or "").strip()[-400:])
        else:
            try:
                mesh_data = parse_msh(msh_path)
                quality = c3d10_quality(mesh_data)
            except MeshError as exc:
                error = str(exc)
            if quality is not None and quality["inverted"]:
                inverted = True
                error = quality_text(quality)
            elif not error and proc.returncode != 0:
                error = "gmsh exit %s: %s" % (proc.returncode,
                                              "; ".join(errors) or "no error message")
        record.append({"order": 2, "size": size, "options": options,
                       "high_order": kind, "ok": not error, "error": error,
                       "seconds": seconds, "quality": quality})
        if not error:
            note = ""
            detail = ""
            if straight:
                note = STRAIGHT_NOTE if failures[0][2] else STRAIGHT_NOTE_GMSH
                detail = failures[0][1]
            return mesh_data, {"order": 2, "size": size,
                               "fallback_reason": "", "fallback_detail": "",
                               "options": options, "attempts": record,
                               "high_order": kind, "note": note,
                               "note_detail": detail, "quality": quality}
        failures.append((kind, error, inverted))
    raise MeshError(
        "order-2 mesh failed for %s at %s mm: curved C3D10: %s; straight-sided "
        "C3D10: %s; the element order is not changed - reduce the mesh size "
        "or mesh this study at order 1" % (name, size, failures[0][1], failures[1][1]))


def merge_part_meshes(part_meshes):
    merged = deck.Mesh({}, {})
    node_offset = 0
    element_offset = 0
    for part_name in sorted(part_meshes):
        part_mesh = part_meshes[part_name]
        id_map = {}
        part_nodes = set()
        for old_id in sorted(part_mesh.nodes):
            new_id = old_id + node_offset
            source = part_mesh.nodes[old_id]
            merged.nodes[new_id] = deck.Node(new_id, source.x, source.y, source.z)
            id_map[old_id] = new_id
            part_nodes.add(new_id)
        part_elements = set()
        for old_id in sorted(part_mesh.elements):
            new_id = old_id + element_offset
            source = part_mesh.elements[old_id]
            merged.elements[new_id] = deck.Element(
                new_id, source.type, tuple(id_map[nid] for nid in source.nodes)
            )
            part_elements.add(new_id)
        merged.node_sets[part_name] = part_nodes
        merged.element_sets[part_name] = part_elements
        node_offset = max(merged.nodes) if merged.nodes else 0
        element_offset = max(merged.elements) if merged.elements else 0
    merged.element_sets["EALL"] = set(merged.elements)
    merged.node_sets["NALL"] = set(merged.nodes)
    return merged


TET_FACES = {
    1: (0, 1, 2),
    2: (0, 3, 1),
    3: (1, 3, 2),
    4: (2, 3, 0),
}


# T-243 (G-114): the C3D10 has the same four faces S1..S4 as the C3D4 (the
# corner nodes are its first four nodes in the CalculiX order); each face also
# carries three mid-edge nodes (core/contacts.FACE_NODES["C3D10"]).
TET10_FACES = {
    1: (0, 1, 2, 4, 5, 6),
    2: (0, 3, 1, 7, 8, 4),
    3: (1, 3, 2, 8, 9, 5),
    4: (2, 3, 0, 9, 7, 6),
}
SURFACE_FACE_TYPES = ("C3D4", "C3D10")


def surface_faces(mesh_data, element_set, axis, value, tolerance=1e-6):
    """(element, face number) of every tet face lying in the plane axis=value.

    C3D4 and C3D10 (G-114): the face is tested on all of its nodes (corners
    and, for C3D10, the mid-edge nodes), so a curved order-2 face that only
    touches the plane at its corners is not taken."""
    faces = []
    for eid in sorted(element_set):
        element = mesh_data.elements[eid]
        if element.type not in SURFACE_FACE_TYPES:
            raise MeshError("surface_faces supports C3D4 and C3D10, got %s"
                            % element.type)
        table = TET10_FACES if element.type == "C3D10" else TET_FACES
        for face, indices in table.items():
            coords = [getattr(mesh_data.nodes[element.nodes[i]], axis) for i in indices]
            if all(abs(coord - value) <= tolerance for coord in coords):
                faces.append((eid, face))
    return faces


def surface_nodes(mesh_data, element_set, axis, value, tolerance=1e-6):
    nodes = set()
    for eid in element_set:
        element = mesh_data.elements[eid]
        for nid in element.nodes:
            if abs(getattr(mesh_data.nodes[nid], axis) - value) <= tolerance:
                nodes.add(nid)
    return nodes


def _next_nonblank(lines, index):
    while index < len(lines) and not lines[index].strip():
        index += 1
    return index


def _check_mesh_format(path):
    raw = Path(path).read_bytes()[:512]
    head = [line.strip() for line in raw.decode("ascii", errors="replace").splitlines() if line.strip()]
    if not head or head[0] != "$MeshFormat":
        raise MeshError("missing $MeshFormat header")
    if len(head) < 2:
        raise MeshError("short $MeshFormat header")
    parts = head[1].split()
    if len(parts) < 2:
        raise MeshError("invalid $MeshFormat version line")
    version, encoding = parts[0], parts[1]
    if encoding != "0":
        raise MeshError("binary MSH %s is not supported; regenerate with gmsh -format msh2" % version)
    if version != "2.2" and not version.startswith("4.1"):
        raise MeshError("unsupported MSH version %s; use 2.2 or 4.1 text" % version)


def parse_msh(path):
    _check_mesh_format(path)
    lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    nodes = {}
    elements = {}
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if line == "$Nodes":
            index = _next_nonblank(lines, index + 1)
            if index >= len(lines):
                break
            header = lines[index].split()
            if len(header) >= 4:
                index = _read_nodes_41(lines, index, nodes)
            else:
                count = int(header[0])
                index += 1
                for _ in range(count):
                    index = _next_nonblank(lines, index)
                    if index >= len(lines) or lines[index].strip().startswith("$End"):
                        break
                    _read_node(lines[index], nodes)
                    index += 1
        elif line == "$Elements":
            index = _next_nonblank(lines, index + 1)
            if index >= len(lines):
                break
            header = lines[index].split()
            if len(header) >= 4:
                index = _read_elements_41(lines, index, elements)
            else:
                count = int(header[0])
                index += 1
                for _ in range(count):
                    index = _next_nonblank(lines, index)
                    if index >= len(lines) or lines[index].strip().startswith("$End"):
                        break
                    _read_element_22(lines[index], elements)
                    index += 1
        index += 1
    if not nodes or not elements:
        raise MeshError("Gmsh mesh has no volume elements")
    mesh_data = deck.Mesh(nodes, elements)
    mesh_data.add_element_set("EALL", elements)
    return mesh_data


def _read_node(line, nodes):
    parts = line.split()
    if len(parts) >= 4:
        nid = int(parts[0])
        nodes[nid] = deck.Node(nid, float(parts[1]), float(parts[2]), float(parts[3]))


def _read_nodes_41(lines, index, nodes):
    block_count = int(lines[index].split()[0])
    index += 1
    for _ in range(block_count):
        index = _next_nonblank(lines, index)
        if index >= len(lines) or lines[index].strip().startswith("$End"):
            break
        block = lines[index].split()
        index += 1
        if not block:
            continue
        count = int(block[-1])
        for _ in range(count):
            index = _next_nonblank(lines, index)
            if index >= len(lines) or lines[index].strip().startswith("$End"):
                return index
            _read_node(lines[index], nodes)
            index += 1
    return index


def _read_element_22(line, elements):
    parts = line.split()
    if len(parts) < 3:
        return
    eid = int(parts[0])
    etype = int(parts[1])
    ntags = int(parts[2])
    conn = [int(value) for value in parts[3 + ntags:]]
    etype_name = TYPE_MAP.get(etype)
    if etype_name and len(conn) >= deck.ELEMENT_NODES[etype_name]:
        elements[eid] = deck.Element(
            eid, etype_name, gmsh_to_ccx(etype, conn[:deck.ELEMENT_NODES[etype_name]]))


def _read_elements_41(lines, index, elements):
    block_count = int(lines[index].split()[0])
    index += 1
    for _ in range(block_count):
        index = _next_nonblank(lines, index)
        if index >= len(lines) or lines[index].strip().startswith("$End"):
            break
        block = lines[index].split()
        index += 1
        if len(block) < 2:
            continue
        if len(block) >= 4:
            etype = int(block[2])
            count = int(block[3])
        else:
            etype = int(block[-2])
            count = int(block[-1])
        etype_name = TYPE_MAP.get(etype)
        needed = deck.ELEMENT_NODES.get(etype_name) if etype_name else None
        for _ in range(count):
            index = _next_nonblank(lines, index)
            if index >= len(lines) or lines[index].strip().startswith("$End"):
                return index
            parts = lines[index].split()
            index += 1
            if needed and len(parts) >= 1 + needed:
                eid = int(parts[0])
                elements[eid] = deck.Element(
                    eid, etype_name,
                    gmsh_to_ccx(etype, [int(value) for value in parts[1:1 + needed]]))
    return index


def _signed_tet_volume(a, b, c, d):
    ax, ay, az = b.x - a.x, b.y - a.y, b.z - a.z
    bx, by, bz = c.x - a.x, c.y - a.y, c.z - a.z
    cx, cy, cz = d.x - a.x, d.y - a.y, d.z - a.z
    return (ax * (by * cz - bz * cy) - ay * (bx * cz - bz * cx) + az * (bx * cy - by * cx)) / 6.0


def _element_tets(element):
    nodes = element.nodes
    if element.type in ("C3D4", "C3D15"):
        return [(nodes[0], nodes[1], nodes[2], nodes[3])]
    if element.type == "C3D8":
        # Six tets about the 0-6 diagonal: the five-tet variant dropped one
        # sixth of every hex, which under-reported mesh volume by 17% (T-141).
        return [
            (nodes[0], nodes[1], nodes[2], nodes[6]),
            (nodes[0], nodes[2], nodes[3], nodes[6]),
            (nodes[0], nodes[3], nodes[7], nodes[6]),
            (nodes[0], nodes[7], nodes[4], nodes[6]),
            (nodes[0], nodes[4], nodes[5], nodes[6]),
            (nodes[0], nodes[5], nodes[1], nodes[6]),
        ]
    if element.type == "C3D6":
        return [
            (nodes[0], nodes[1], nodes[2], nodes[3]),
            (nodes[0], nodes[1], nodes[3], nodes[4]),
            (nodes[0], nodes[3], nodes[5], nodes[4]),
        ]
    return []


C3D10_POINTS = [
    (0.5854101966249685, 0.1381966011250105, 0.1381966011250105, 0.1381966011250105),
    (0.1381966011250105, 0.5854101966249685, 0.1381966011250105, 0.1381966011250105),
    (0.1381966011250105, 0.1381966011250105, 0.5854101966249685, 0.1381966011250105),
    (0.1381966011250105, 0.1381966011250105, 0.1381966011250105, 0.5854101966249685),
    (0.25, 0.25, 0.25, 0.25),
]


def _c3d10_derivatives(l1, l2, l3):
    l4 = 1.0 - l1 - l2 - l3
    return [
        (4*l1-1, 0, 0),
        (0, 4*l2-1, 0),
        (0, 0, 4*l3-1),
        (1-4*l4, 1-4*l4, 1-4*l4),
        (4*l2, 4*l1, 0),
        (0, 4*l3, 4*l2),
        (4*l3, 0, 4*l1),
        (4*(l4-l1), -4*l1, -4*l1),
        (-4*l2, 4*(l4-l2), -4*l2),
        (-4*l3, -4*l3, 4*(l4-l3)),
    ]


def _c3d10_determinant(mesh_data, element, bary):
    """det(J) of a C3D10 (CalculiX node order, see GMSH_TO_CCX) at the
    barycentric point bary = (l1, l2, l3, l4), l4 belonging to corner 3.

    Derivatives are taken with respect to (l1, l2, l3); the sign is flipped
    so a positively oriented straight-sided tet (corner signed volume > 0)
    gives det = 6 x volume > 0 everywhere. C3D10_POINTS are the 4-point
    integration points CalculiX uses for C3D10 plus the centroid."""
    l1, l2, l3, l4 = bary
    derivatives = _c3d10_derivatives(l1, l2, l3)
    jacobian = [[0.0, 0.0, 0.0] for _ in range(3)]
    for nid, deriv in zip(element.nodes, derivatives):
        node = mesh_data.nodes[nid]
        for row in range(3):
            jacobian[row][0] += deriv[row] * node.x
            jacobian[row][1] += deriv[row] * node.y
            jacobian[row][2] += deriv[row] * node.z
    a, b, c = jacobian[0]
    d, e, f = jacobian[1]
    g, h, i = jacobian[2]
    return -(a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g))


def volume_mm3(mesh_data, element_set=None):
    """Sum of positive element volumes (mm3) for a mesh or an element subset."""
    total = 0.0
    for eid in sorted(mesh_data.elements):
        if element_set is not None and eid not in element_set:
            continue
        element = mesh_data.elements[eid]
        for tet in _element_tets(element):
            try:
                total += abs(_signed_tet_volume(*(mesh_data.nodes[nid] for nid in tet)))
            except KeyError:
                continue
    return total


def check_quality(mesh_data, size=None):
    for eid in sorted(mesh_data.elements):
        element = mesh_data.elements[eid]
        if element.type == "C3D10":
            corner = _signed_tet_volume(*(mesh_data.nodes[nid] for nid in element.nodes[:4]))
            if corner <= 0.0:
                raise MeshError(
                    "nonpositive corner Jacobian in element %d (C3D10), signed volume %s; reduce mesh size"
                    % (eid, format(corner, ".6g"))
                )
            for bary in C3D10_POINTS:
                determinant = _c3d10_determinant(mesh_data, element, bary)
                if determinant <= 0.0:
                    hint = "set Mesh.HighOrderOptimize = 2 or reduce mesh size"
                    if size is not None:
                        hint += " below %s" % size
                    raise MeshError(
                        "nonpositive high-order Jacobian in element %d (C3D10), determinant %s; %s"
                        % (eid, format(determinant, ".6g"), hint)
                    )
            continue
        for tet in _element_tets(element):
            volume = _signed_tet_volume(*(mesh_data.nodes[nid] for nid in tet))
            if volume <= 0.0:
                hint = "; reduce mesh size" if size is None else "; reduce mesh size below %s" % size
                raise MeshError(
                    "nonpositive/inverted Jacobian in element %d (%s), signed volume %s%s"
                    % (eid, element.type, format(volume, ".6g"), hint)
                )


# T-246 (G-138): where the C3D10 Jacobian is checked - the 10 nodes (4
# corners, 6 mid-edge points; CalculiX order, barycentric (l1, l2, l3, l4)
# with l4 belonging to corner 3) plus C3D10_POINTS (CalculiX's 4 integration
# points and the centroid). G-138's inverted element was negative only at a
# mid-edge node, which the integration points alone do not see.
C3D10_NODE_POINTS = [
    (1.0, 0.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0), (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
    (0.5, 0.5, 0.0, 0.0), (0.0, 0.5, 0.5, 0.0), (0.5, 0.0, 0.5, 0.0),
    (0.5, 0.0, 0.0, 0.5), (0.0, 0.5, 0.0, 0.5), (0.0, 0.0, 0.5, 0.5),
]
C3D10_CHECK_POINTS = C3D10_NODE_POINTS + C3D10_POINTS
# Regular unit tetrahedron (edge vectors as columns) for the corner SICN.
_SQ3 = 3.0 ** 0.5
_REGULAR_INV = None


def _regular_inverse():
    global _REGULAR_INV
    if _REGULAR_INV is None:
        # W = [[1, 1/2, 1/2], [0, sqrt3/2, sqrt3/6], [0, 0, sqrt(2/3)]]
        a, b, c = 1.0, 0.5, 0.5
        e, f = _SQ3 / 2.0, _SQ3 / 6.0
        i = (2.0 / 3.0) ** 0.5
        # Upper-triangular inverse.
        _REGULAR_INV = [[1.0 / a, -b / (a * e), (b * f - c * e) / (a * e * i)],
                        [0.0, 1.0 / e, -f / (e * i)],
                        [0.0, 0.0, 1.0 / i]]
    return _REGULAR_INV


def _cross(u, v):
    return (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2],
            u[0] * v[1] - u[1] * v[0])


def _dot(u, v):
    return u[0] * v[0] + u[1] * v[1] + u[2] * v[2]


def corner_sicn(a, b, c, d):
    """Signed inverse condition number of a tet's corner (straight) shape:
    1 for a regular tet, 0 for a flat one, negative when inverted (Knupp's
    3 / (|T| |T^-1|) with T = A W^-1; gmsh's SICN uses the same scale)."""
    edges = [(b.x - a.x, b.y - a.y, b.z - a.z), (c.x - a.x, c.y - a.y, c.z - a.z),
             (d.x - a.x, d.y - a.y, d.z - a.z)]
    winv = _regular_inverse()
    # Columns of T = A W^-1.
    cols = []
    for j in range(3):
        cols.append(tuple(sum(edges[k][r] * winv[k][j] for k in range(3))
                          for r in range(3)))
    det = _dot(cols[0], _cross(cols[1], cols[2]))
    norm = sum(_dot(col, col) for col in cols) ** 0.5
    adj = sum(_dot(x, x) for x in (_cross(cols[1], cols[2]), _cross(cols[2], cols[0]),
                                    _cross(cols[0], cols[1]))) ** 0.5
    if norm == 0.0 or adj == 0.0:
        return 0.0
    return 3.0 * det / (norm * adj)


def _quality_python(mesh_data, eids):
    tables = [_c3d10_derivatives(*point[:3]) for point in C3D10_CHECK_POINTS]
    out = []
    for eid in eids:
        element = mesh_data.elements[eid]
        nodes = [mesh_data.nodes[nid] for nid in element.nodes]
        corner = 6.0 * _signed_tet_volume(*nodes[:4])
        scale = abs(corner) or 1.0
        worst = None
        for derivatives in tables:
            jac = [[0.0, 0.0, 0.0] for _ in range(3)]
            for node, deriv in zip(nodes, derivatives):
                for row in range(3):
                    jac[row][0] += deriv[row] * node.x
                    jac[row][1] += deriv[row] * node.y
                    jac[row][2] += deriv[row] * node.z
            det = -_dot(jac[0], _cross(jac[1], jac[2]))
            worst = det if worst is None else min(worst, det)
        scaled = worst / scale if corner > 0.0 else -abs(worst) / scale - 1.0
        out.append((eid, scaled, corner_sicn(*nodes[:4])))
    return out


def _quality_numpy(np, mesh_data, eids):
    node_ids = sorted({nid for eid in eids for nid in mesh_data.elements[eid].nodes})
    index = {nid: position for position, nid in enumerate(node_ids)}
    coords = np.array([(mesh_data.nodes[nid].x, mesh_data.nodes[nid].y,
                        mesh_data.nodes[nid].z) for nid in node_ids], dtype=float)
    conn = np.array([[index[nid] for nid in mesh_data.elements[eid].nodes]
                     for eid in eids], dtype=np.int64)
    points = coords[conn]                                   # (E, 10, 3)
    tables = np.array([_c3d10_derivatives(*point[:3])
                       for point in C3D10_CHECK_POINTS], dtype=float)  # (P, 10, 3)
    jac = np.einsum("pnr,enc->eprc", tables, points)        # (E, P, 3, 3)
    dets = -np.linalg.det(jac)                              # (E, P)
    a, b, c, d = (points[:, i, :] for i in range(4))
    corner = np.einsum("ei,ei->e", np.cross(b - a, c - a), d - a)
    scale = np.where(np.abs(corner) > 0.0, np.abs(corner), 1.0)
    worst = dets.min(axis=1)
    scaled = np.where(corner > 0.0, worst / scale, -np.abs(worst) / scale - 1.0)
    winv = np.array(_regular_inverse(), dtype=float)
    amat = np.stack([b - a, c - a, d - a], axis=2)          # columns = edges
    tmat = amat @ winv
    t0, t1, t2 = tmat[:, :, 0], tmat[:, :, 1], tmat[:, :, 2]
    det = np.einsum("ei,ei->e", t0, np.cross(t1, t2))
    norm = np.sqrt((tmat ** 2).sum(axis=(1, 2)))
    adj = np.sqrt((np.cross(t1, t2) ** 2).sum(axis=1) + (np.cross(t2, t0) ** 2).sum(axis=1)
                  + (np.cross(t0, t1) ** 2).sum(axis=1))
    denominator = norm * adj
    sicn = np.where(denominator > 0.0, 3.0 * det / np.where(denominator > 0.0,
                                                             denominator, 1.0), 0.0)
    return [(eid, float(s), float(q)) for eid, s, q in zip(eids, scaled, sicn)]


def c3d10_quality(mesh_data, use_numpy=True):
    """T-246: Jacobian check of every C3D10 of a mesh.

    For each element the determinant of the isoparametric Jacobian is
    evaluated at C3D10_CHECK_POINTS and divided by that of its straight corner
    tet (scaled Jacobian: 1 for a straight-sided element, <= 0 inverted; an
    element whose corner tet is itself inverted scores below -1). Returns
    {elements, inverted, min_scaled_jacobian, worst_element, min_sicn,
    points}; 'inverted' counts elements with a nonpositive value anywhere."""
    eids = [eid for eid in sorted(mesh_data.elements)
            if mesh_data.elements[eid].type == "C3D10"]
    if not eids:
        return {"elements": 0, "inverted": 0, "min_scaled_jacobian": None,
                "worst_element": None, "min_sicn": None,
                "points": len(C3D10_CHECK_POINTS)}
    rows = None
    if use_numpy:
        try:
            import numpy as np
        except ImportError:
            np = None
        if np is not None:
            rows = _quality_numpy(np, mesh_data, eids)
    if rows is None:
        rows = _quality_python(mesh_data, eids)
    inverted = sum(1 for _eid, scaled, _sicn in rows if scaled <= 0.0)
    worst = min(rows, key=lambda row: row[1])
    return {"elements": len(rows), "inverted": inverted,
            "min_scaled_jacobian": round(worst[1], 6), "worst_element": worst[0],
            "min_sicn": round(min(row[2] for row in rows), 6),
            "points": len(C3D10_CHECK_POINTS)}


def quality_text(quality):
    """'30 of 10205 C3D10 elements inverted (nonpositive high-order Jacobian;
    min scaled Jacobian -0.0018 in element 812)'."""
    return ("%d of %d C3D10 elements inverted (nonpositive high-order Jacobian; "
            "min scaled Jacobian %s in element %s)"
            % (quality["inverted"], quality["elements"],
               format(quality["min_scaled_jacobian"], ".4g"), quality["worst_element"]))


def groups(msh):
    return {"node_sets": msh.node_sets, "element_sets": msh.element_sets}


__all__ = ["MeshError", "MeshReport", "mesh", "parse_msh", "groups", "gmsh_to_ccx",
           "GMSH_TO_CCX", "geo_lines", "check_quality", "c3d10_quality",
           "quality_text", "gmsh_errors", "STRAIGHT_NOTE"]
