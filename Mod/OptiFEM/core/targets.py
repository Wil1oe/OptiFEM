"""Resolve study targets (face, point, box) to deterministic node sets.

Targets carry stable references written by the UI: part + FaceN / VertexN, or a
box. Resolution happens per variant, after meshing, on that variant's node ids.
"""

import hashlib
import json
import math

DOF_NAMES = ("ux", "uy", "uz", "rx", "ry", "rz")
AXES = {"x": 0, "y": 1, "z": 2}


class TargetError(ValueError):
    pass


def _coords(mesh, nid):
    node = mesh.nodes[nid]
    return (node.x, node.y, node.z)


def _part_nodes(mesh, part):
    nodes = mesh.node_sets.get(part)
    if nodes is None:
        names = ", ".join(sorted(mesh.node_sets)[:10]) or "(none)"
        raise TargetError("part %r has no node set; available: %s" % (part, names))
    if not nodes:
        raise TargetError("part %r has no nodes" % part)
    return nodes


def nodes_on_plane(mesh, part, axis, value, tolerance=1e-4):
    index = AXES.get(axis)
    if index is None:
        raise TargetError("unknown axis %r; use x, y, or z" % axis)
    result = []
    for nid in _part_nodes(mesh, part):
        if abs(_coords(mesh, nid)[index] - float(value)) <= tolerance:
            result.append(nid)
    return sorted(result)


def nearest_node(mesh, part, point):
    nodes = _part_nodes(mesh, part)
    best = None
    best_distance = None
    for nid in nodes:
        coords = _coords(mesh, nid)
        distance = math.sqrt(sum((coords[i] - float(point[i])) ** 2 for i in range(3)))
        if best_distance is None or distance < best_distance:
            best, best_distance = nid, distance
    return best, best_distance


def nodes_in_box(mesh, part, box):
    nodes = _part_nodes(mesh, part)
    lows = []
    highs = []
    for axis in ("x", "y", "z"):
        bounds = box.get(axis)
        if not bounds or len(bounds) != 2:
            raise TargetError("box target needs x/y/z [min, max] bounds")
        lows.append(min(float(item) for item in bounds))
        highs.append(max(float(item) for item in bounds))
    result = []
    for nid in nodes:
        coords = _coords(mesh, nid)
        if all(lows[i] - 1e-9 <= coords[i] <= highs[i] + 1e-9 for i in range(3)):
            result.append(nid)
    return sorted(result)


def set_name(target):
    digest = hashlib.sha1(json.dumps(target, sort_keys=True).encode("utf-8")).hexdigest()[:8]
    return "TGT_%s" % digest


SURFACE_LABELS = {"Plane": "plane", "Cylinder": "cylinder", "Cone": "cone",
                  "Sphere": "sphere", "Torus": "torus"}
SUPPORTED_SURFACES = ("Plane", "Cylinder", "Cone")


def _surface_kind(surface):
    """Classify a face surface by FreeCAD TypeId, independent of the binding."""
    if surface is None:
        return "Unknown"
    type_id = str(getattr(surface, "TypeId", "") or type(surface).__name__)
    for key in ("Plane", "Cylinder", "Cone", "Sphere", "Torus"):
        if key in type_id:
            return key
    return type_id or "Unknown"


def surface_label(kind):
    return SURFACE_LABELS.get(kind, str(kind).lower())


def face_surface(doc, target):
    """Return (part, sub, face) after validating the subelement is a Face."""
    part, sub = target.get("part"), target.get("sub")
    if doc is None:
        raise TargetError(
            "face target %s.%s needs an open document to resolve; pass a plane "
            "(axis/value) or pick a face while the model is open" % (part, sub))
    try:
        shape = doc.getObject(part).Shape
        face = shape.getElement(sub)
    except Exception as exc:
        raise TargetError("TGT_RESOLVE: cannot resolve %s.%s: %s" % (part, sub, exc))
    shape_type = getattr(face, "ShapeType", "") or ""
    if shape_type != "Face":
        label = {"Edge": "an edge", "Vertex": "a vertex"}.get(
            shape_type, "a %s" % (shape_type.lower() or "non-face"))
        raise TargetError(
            "TGT_TYPE: target %s.%s is %s; select a face instead" % (part, sub, label))
    return part, sub, face


def _vector(value, default=(0.0, 0.0, 0.0)):
    if value is None:
        return default
    try:
        return (float(value.x), float(value.y), float(value.z))
    except Exception:
        try:
            return tuple(float(item) for item in value)
        except Exception:
            return default


def _unit(vector):
    length = math.sqrt(sum(item * item for item in vector)) or 1.0
    return tuple(item / length for item in vector)


def _dot(first, second):
    return sum(a * b for a, b in zip(first, second))


def _radial(mesh, nid, center, axis):
    coords = _coords(mesh, nid)
    rel = (coords[0] - center[0], coords[1] - center[1], coords[2] - center[2])
    axial = _dot(rel, axis)
    radial = math.sqrt(max(0.0, _dot(rel, rel) - axial * axial))
    return axial, radial


def _axial_bounds(face, center, axis):
    box = getattr(face, "BoundBox", None)
    if box is None:
        return None, None
    corners = [(x, y, z)
               for x in (getattr(box, "XMin", 0.0), getattr(box, "XMax", 0.0))
               for y in (getattr(box, "YMin", 0.0), getattr(box, "YMax", 0.0))
               for z in (getattr(box, "ZMin", 0.0), getattr(box, "ZMax", 0.0))]
    values = [_dot((c[0] - center[0], c[1] - center[1], c[2] - center[2]), axis)
              for c in corners]
    return min(values), max(values)


def nodes_on_cylinder(mesh, part, center, axis, radius, low=None, high=None,
                      tolerance=1e-4):
    nodes = []
    for nid in _part_nodes(mesh, part):
        axial, radial = _radial(mesh, nid, center, axis)
        if abs(radial - float(radius)) > tolerance:
            continue
        if low is not None and axial < low - tolerance:
            continue
        if high is not None and axial > high + tolerance:
            continue
        nodes.append(nid)
    return sorted(nodes)


def nodes_on_cone(mesh, part, center, axis, radius1, radius2, height,
                  tolerance=1e-4):
    height = float(height) or 0.0
    nodes = []
    for nid in _part_nodes(mesh, part):
        axial, radial = _radial(mesh, nid, center, axis)
        if height and (axial < -tolerance or axial > height + tolerance):
            continue
        fraction = (axial / height) if height else 0.0
        expected = float(radius1) + (float(radius2) - float(radius1)) * fraction
        if abs(radial - expected) > tolerance:
            continue
        nodes.append(nid)
    return sorted(nodes)


def _plane_from_face(part, sub, face):
    try:
        normal = face.normalAt(0, 0)
    except TypeError:
        try:
            normal = face.normalAt(0)
        except TypeError as exc:
            raise TargetError("TGT_NORMAL: cannot compute the normal of face %s.%s: %s"
                              % (part, sub, exc))
    point = face.CenterOfMass
    axis_index = max(range(3), key=lambda index: abs((normal.x, normal.y, normal.z)[index]))
    return ("xyz"[axis_index], (point.x, point.y, point.z)[axis_index])


# ---------------------------------------------------------------------------
# T-243 (G-126): flat faces of any orientation
# ---------------------------------------------------------------------------
# A planar face resolves by its plane (point + unit normal from the FreeCAD
# face) and its outline (the face's wires, discretised and projected into
# the plane): a node must lie on the plane AND inside the outline (holes
# excluded by the even-odd rule, nodes on the outline included). Both
# tolerances are mesh-relative (typical element edge h of the part):
#   plane distance  <= max(tolerance, PLANE_TOL_FACTOR x h)
#   outline margin  <= max(10 x tolerance, OUTLINE_TOL_FACTOR x h)
# Curved faces (cylinder, cone) keep their own path.

PLANE_TOL_FACTOR = 1e-3
OUTLINE_TOL_FACTOR = 0.05
OUTLINE_DEFLECTION_FACTOR = 0.01
EDGE_SAMPLE = 2000


def part_edge_length(mesh, part):
    """Median corner-edge length of (up to EDGE_SAMPLE) elements of a part;
    None when the mesh carries no elements for it."""
    element_ids = (getattr(mesh, "element_sets", None) or {}).get(part)
    if not element_ids:
        return None
    lengths = []
    for eid in sorted(element_ids)[:EDGE_SAMPLE]:
        element = mesh.elements.get(eid)
        if element is None:
            continue
        corners = element.nodes[:4] if element.type in ("C3D4", "C3D10") \
            else element.nodes[:min(len(element.nodes), 8)]
        points = [_coords(mesh, nid) for nid in corners]
        for i in range(len(points)):
            for j in range(i + 1, len(points)):
                lengths.append(math.sqrt(sum((points[i][k] - points[j][k]) ** 2
                                             for k in range(3))))
    if not lengths:
        return None
    lengths.sort()
    return lengths[len(lengths) // 2]


def _plane_frame(normal):
    """Two unit vectors spanning the plane with the given unit normal."""
    helper = (1.0, 0.0, 0.0) if abs(normal[0]) < 0.9 else (0.0, 1.0, 0.0)
    u = (normal[1] * helper[2] - normal[2] * helper[1],
         normal[2] * helper[0] - normal[0] * helper[2],
         normal[0] * helper[1] - normal[1] * helper[0])
    u = _unit(u)
    v = (normal[1] * u[2] - normal[2] * u[1], normal[2] * u[0] - normal[0] * u[2],
         normal[0] * u[1] - normal[1] * u[0])
    return u, _unit(v)


def _face_normal(part, sub, face):
    surface = getattr(face, "Surface", None)
    axis = getattr(surface, "Axis", None)
    if axis is not None:
        normal = _vector(axis)
        if any(normal):
            return _unit(normal)
    try:
        normal = face.normalAt(0, 0)
    except TypeError:
        try:
            normal = face.normalAt(0)
        except TypeError as exc:
            raise TargetError("TGT_NORMAL: cannot compute the normal of face %s.%s: %s"
                              % (part, sub, exc))
    return _unit(_vector(normal))


def _face_outline(face, deflection):
    """The face's wires as lists of 3D points, or [] when unavailable."""
    loops = []
    for wire in getattr(face, "Wires", None) or []:
        points = None
        try:
            points = wire.discretize(Deflection=deflection)
        except Exception:
            try:
                points = wire.discretize(64)
            except Exception:
                points = None
        if points:
            loops.append([_vector(point) for point in points])
    return loops


def _segment_distance_2d(p, a, b):
    ab = (b[0] - a[0], b[1] - a[1])
    length = ab[0] * ab[0] + ab[1] * ab[1]
    t = 0.0 if not length else max(0.0, min(1.0, ((p[0] - a[0]) * ab[0] +
                                                  (p[1] - a[1]) * ab[1]) / length))
    q = (a[0] + t * ab[0], a[1] + t * ab[1])
    return math.hypot(p[0] - q[0], p[1] - q[1])


def _inside_outline(point, loops, margin):
    """Even-odd point-in-polygon over all loops, or within margin of a loop."""
    inside = False
    for loop in loops:
        count = len(loop)
        for i in range(count):
            a, b = loop[i], loop[(i + 1) % count]
            if _segment_distance_2d(point, a, b) <= margin:
                return True
            if (a[1] > point[1]) != (b[1] > point[1]):
                x = a[0] + (point[1] - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
                if point[0] < x:
                    inside = not inside
    return inside


def nodes_on_flat_face(mesh, part, point, normal, loops=None, tolerance=1e-4,
                       edge=None):
    """Part nodes on the plane (point, normal) and inside the outline loops
    (3D points on the plane); (nodes, plane_tol, outline_tol)."""
    normal = _unit(normal)
    plane_tol = float(tolerance)
    outline_tol = 10.0 * float(tolerance)
    if edge:
        plane_tol = max(plane_tol, PLANE_TOL_FACTOR * edge)
        outline_tol = max(outline_tol, OUTLINE_TOL_FACTOR * edge)
    u, v = _plane_frame(normal)
    flat = []
    for loop in loops or []:
        flat.append([(_dot(_sub3(q, point), u), _dot(_sub3(q, point), v)) for q in loop])
    nodes = []
    for nid in _part_nodes(mesh, part):
        rel = _sub3(_coords(mesh, nid), point)
        if abs(_dot(rel, normal)) > plane_tol:
            continue
        if flat and not _inside_outline((_dot(rel, u), _dot(rel, v)), flat, outline_tol):
            continue
        nodes.append(nid)
    return sorted(nodes), plane_tol, outline_tol


def _sub3(p, q):
    return (p[0] - q[0], p[1] - q[1], p[2] - q[2])


def _flat_nodes(mesh, part, sub, face, tolerance):
    normal = _face_normal(part, sub, face)
    point = _vector(getattr(face, "CenterOfMass", None))
    edge = part_edge_length(mesh, part)
    deflection = max(1e-4, OUTLINE_DEFLECTION_FACTOR * edge) if edge else 0.01
    loops = _face_outline(face, deflection)
    nodes, plane_tol, outline_tol = nodes_on_flat_face(
        mesh, part, point, normal, loops, tolerance, edge)
    detail = {"surface": "Plane", "point": list(point), "normal": list(normal),
              "tolerance": plane_tol, "outline_tolerance": outline_tol,
              "outline_loops": len(loops), "edge_mm": edge}
    dominant = max(range(3), key=lambda index: abs(normal[index]))
    if abs(normal[dominant]) >= 1.0 - 1e-9:
        detail["axis"] = "xyz"[dominant]
        detail["value"] = point[dominant]
    return nodes, detail


def _face_plane(doc, target):
    """Axis/value of a planar face (kept for callers and tests)."""
    part, sub, face = face_surface(doc, target)
    kind = _surface_kind(getattr(face, "Surface", None))
    if kind != "Plane":
        raise TargetError(
            "TGT_NONPLANAR: face %s.%s is not planar (%s); use a box or point target"
            % (part, sub, kind))
    return _plane_from_face(part, sub, face)


def _curved_nodes(mesh, part, sub, face, kind, tolerance):
    surface = getattr(face, "Surface", None)
    center = _vector(getattr(surface, "Center", None))
    axis = _unit(_vector(getattr(surface, "Axis", None), (0.0, 0.0, 1.0)))
    if kind == "Cylinder":
        radius = float(getattr(surface, "Radius", 0.0) or 0.0)
        low, high = _axial_bounds(face, center, axis)
        nodes = nodes_on_cylinder(mesh, part, center, axis, radius, low, high, tolerance)
        detail = {"surface": "Cylinder", "axis": list(axis), "center": list(center),
                  "radius": radius, "tolerance": tolerance, "axial": [low, high]}
    else:
        radius1 = float(getattr(surface, "Radius1", 0.0) or 0.0)
        radius2 = float(getattr(surface, "Radius2", 0.0) or 0.0)
        height = float(getattr(surface, "Height", 0.0) or 0.0)
        nodes = nodes_on_cone(mesh, part, center, axis, radius1, radius2, height, tolerance)
        detail = {"surface": "Cone", "axis": list(axis), "center": list(center),
                  "radius1": radius1, "radius2": radius2, "height": height,
                  "tolerance": tolerance}
    return nodes, detail


def resolve_target(mesh, target, doc=None, tolerance=1e-4):
    """Return {'node_set', 'nodes', 'count', 'kind', 'detail'} for a target."""
    if not isinstance(target, dict) or not target.get("part"):
        raise TargetError("target needs a part name")
    part = target["part"]
    kind = target.get("kind") or "face"
    nodes = []
    detail = {}
    if kind == "box":
        nodes = nodes_in_box(mesh, part, target.get("box") or {})
        detail = {"box": target.get("box")}
    elif kind == "point":
        point = target.get("point")
        if point is None and doc is not None and target.get("sub"):
            vertex = doc.getObject(part).Shape.getElement(target["sub"])
            point = (vertex.Point.x, vertex.Point.y, vertex.Point.z)
        if point is None:
            raise TargetError("point target %r needs coordinates or a vertex" % part)
        node, distance = nearest_node(mesh, part, point)
        nodes = [node]
        detail = {"point": list(point), "distance": distance}
    elif kind == "face":
        plane = target.get("plane")
        if plane:
            axis, value = plane["axis"], plane["value"]
            nodes = nodes_on_plane(mesh, part, axis, value, tolerance)
            detail = {"surface": "Plane", "axis": axis, "value": value,
                      "tolerance": tolerance}
        else:
            part, sub, face = face_surface(doc, target)
            surface_kind = _surface_kind(getattr(face, "Surface", None))
            if surface_kind == "Plane":
                nodes, detail = _flat_nodes(mesh, part, sub, face, tolerance)
            elif surface_kind in ("Cylinder", "Cone"):
                nodes, detail = _curved_nodes(mesh, part, sub, face, surface_kind,
                                              tolerance)
            else:
                supported = ", ".join(surface_label(item) for item in SUPPORTED_SURFACES)
                raise TargetError(
                    "TGT_NONPLANAR: face %s.%s is a %s, which is not supported; "
                    "supported surfaces: %s" % (part, sub, surface_label(surface_kind),
                                                supported))
    else:
        raise TargetError("unknown target kind %r" % kind)
    if not nodes:
        part_nodes = _part_nodes(mesh, part)
        if detail.get("surface") in ("Cylinder", "Cone"):
            center = _vector(detail.get("center")) if detail.get("center") else (0.0, 0.0, 0.0)
            axis = _unit(detail.get("axis") or (0.0, 0.0, 1.0))
            radii = sorted({round(_radial(mesh, nid, center, axis)[1], 4)
                            for nid in part_nodes})
            raise TargetError(
                "target %s (%s) matched no nodes on %r; surface: %s; part has %d nodes; "
                "candidate radii: %s" % (target.get("sub") or kind, kind, part,
                                         surface_label(detail["surface"]),
                                         len(part_nodes), radii[:8]))
        if detail.get("normal"):
            normal = _unit(detail["normal"])
            point = _vector(detail.get("point"))
            raise TargetError(
                "target %s (%s) matched no nodes on part %r; plane point %s normal "
                "%s, tolerance %.3g mm, outline margin %.3g mm; part has %d nodes"
                % (target.get("sub") or kind, kind, part,
                   [round(x, 4) for x in point], [round(x, 4) for x in normal],
                   detail.get("tolerance") or 0.0,
                   detail.get("outline_tolerance") or 0.0, len(part_nodes)))
        planes = sorted({round(_coords(mesh, nid)[i], 4) for nid in part_nodes
                         for i in range(3)})
        raise TargetError(
            "target %s (%s) matched no nodes on part %r; part has %d nodes; "
            "candidate planes: %s" % (target.get("sub") or kind, kind, part,
                                      len(part_nodes), planes[:12]))
    name = set_name(target)
    mesh.node_sets[name] = set(nodes)
    return {"node_set": name, "nodes": nodes, "count": len(nodes), "kind": kind,
            "detail": detail}
