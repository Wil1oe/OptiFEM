"""Contact-pair detection and overrides (SPEC 5.7, S3 bootstrap).

Headless first slice: enumerate final parts, propose contact/tie candidates from
B-rep proximity and overlap, score confidence, expose a stable part-pair graph,
and flag ambiguous pairs for review. No UI, no solver injection, no mesh run.
"""

from dataclasses import dataclass, field
from typing import Iterable, List, Optional

from . import parts as parts_mod

CONTACT_TYPES = ("contact", "tie", "frictionless", "rough", "nosep", "ignore")
DEFAULT_TOLERANCE = 0.5      # mm: touching/contact window
DEFAULT_REVIEW = 3.0         # mm: wider window that only flags for review
DEFAULT_MIN_CONFIDENCE = 0.5
OVERLAP_EPSILON = 1e-6       # mm^3


@dataclass(frozen=True)
class ContactEvidence:
    distance: float = 0.0
    overlap_volume: float = 0.0
    face_a: str = ""
    face_b: str = ""
    method: str = "brep"

    def to_dict(self):
        return {"distance": self.distance, "overlap_volume": self.overlap_volume,
                "face_a": self.face_a, "face_b": self.face_b,
                "method": self.method}


@dataclass
class ContactPair:
    a: str
    b: str
    type: str = "ignore"
    confidence: float = 0.0
    evidence: ContactEvidence = field(default_factory=ContactEvidence)
    flagged: bool = False
    reason: str = ""

    def to_dict(self):
        return {"a": self.a, "b": self.b, "type": self.type,
                "confidence": round(self.confidence, 4),
                "flagged": self.flagged, "reason": self.reason,
                "evidence": self.evidence.to_dict()}


@dataclass
class ContactGraph:
    parts: List[str] = field(default_factory=list)
    pairs: List[ContactPair] = field(default_factory=list)

    def above(self, threshold: float = DEFAULT_MIN_CONFIDENCE):
        return [pair for pair in self.pairs
                if pair.confidence >= threshold and pair.type != "ignore"]

    def flagged(self):
        return [pair for pair in self.pairs if pair.flagged]

    def adjacency(self):
        graph = {name: [] for name in self.parts}
        for pair in self.above():
            graph.setdefault(pair.a, []).append(pair.b)
            graph.setdefault(pair.b, []).append(pair.a)
        return {name: sorted(set(neighbours)) for name, neighbours in graph.items()}

    def to_dict(self):
        return {"parts": list(self.parts), "pairs": [p.to_dict() for p in self.pairs],
                "adjacency": self.adjacency(),
                "flagged": [p.to_dict() for p in self.flagged()]}


def _faces_from_info(info) -> tuple:
    faces = []
    for item in info or []:
        try:
            kind = str(item[0])
            index = int(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if kind.lower().startswith("face"):
            faces.append("Face%d" % (index + 1))
    return (faces[0] if faces else "", faces[1] if len(faces) > 1 else "")


def distance_between(shape_a, shape_b):
    """B-rep distance plus supporting face ids when the kernel reports them."""
    try:
        result = shape_a.distToShape(shape_b)
    except Exception:
        return None, ("", "")
    try:
        distance = float(result[0])
    except (TypeError, ValueError, IndexError):
        return None, ("", "")
    faces = _faces_from_info(result[2] if len(result) > 2 else [])
    if not any(faces):
        faces = _nearest_faces(shape_a, shape_b)
    return distance, faces


def _nearest_faces(shape_a, shape_b):
    """Fallback evidence: first face of each shape (stable, not geometric)."""
    try:
        face_a = "Face1" if list(shape_a.Faces) else ""
        face_b = "Face1" if list(shape_b.Faces) else ""
        return (face_a, face_b)
    except Exception:
        return ("", "")


def overlap_volume(shape_a, shape_b) -> float:
    try:
        return float(shape_a.common(shape_b).Volume)
    except Exception:
        return 0.0


def classify(distance: Optional[float], overlap: float,
             tolerance: float = DEFAULT_TOLERANCE, review: float = DEFAULT_REVIEW,
             min_confidence: float = DEFAULT_MIN_CONFIDENCE) -> dict:
    """Turn proximity numbers into a typed pair with confidence and a flag."""
    if distance is None:
        return {"type": "ignore", "confidence": 0.0, "flagged": True,
                "reason": "no B-rep distance available"}
    if overlap > OVERLAP_EPSILON:
        return {"type": "tie", "confidence": 0.99, "flagged": False,
                "reason": "interpenetrating solids"}
    if distance <= tolerance:
        confidence = 1.0 if distance <= 1e-6 else max(0.0, 1.0 - distance / review)
        flagged = confidence < min_confidence
        reason = "" if not flagged else "low confidence contact (gap %.3f mm)" % distance
        return {"type": "contact" if not flagged else "ignore",
                "confidence": confidence, "flagged": flagged, "reason": reason}
    if distance <= review:
        return {"type": "ignore", "confidence": max(0.0, 1.0 - distance / review),
                "flagged": True,
                "reason": "gap %.3f mm exceeds tolerance %.3f mm" % (distance, tolerance)}
    return {"type": "none", "confidence": 0.0, "flagged": False,
            "reason": "beyond review window"}


def propose_pairs(doc, tolerance: float = DEFAULT_TOLERANCE,
                  review: float = DEFAULT_REVIEW,
                  min_confidence: float = DEFAULT_MIN_CONFIDENCE) -> ContactGraph:
    """Detect candidates between final parts; feature duplicates never appear."""
    refs = parts_mod.list_solids(doc)
    names = [ref.name for ref in refs]
    graph = ContactGraph(parts=sorted(names))
    for index, first in enumerate(refs):
        for second in refs[index + 1:]:
            shape_a = getattr(first.object, "Shape", None)
            shape_b = getattr(second.object, "Shape", None)
            if shape_a is None or shape_b is None:
                continue
            distance, faces = distance_between(shape_a, shape_b)
            verdict = classify(distance, overlap_volume(shape_a, shape_b),
                               tolerance, review, min_confidence)
            if verdict["type"] == "none":
                continue
            a, b = sorted((first.name, second.name))
            pair = ContactPair(a=a, b=b, type=verdict["type"],
                               confidence=float(verdict["confidence"]),
                               evidence=ContactEvidence(
                                   distance=distance or 0.0,
                                   overlap_volume=overlap_volume(shape_a, shape_b),
                                   face_a=faces[0], face_b=faces[1]),
                               flagged=bool(verdict["flagged"]),
                               reason=verdict["reason"])
            graph.pairs.append(pair)
    graph.pairs.sort(key=lambda pair: (pair.a, pair.b))
    return graph


# ---------------------------------------------------------------------------
# Mesh-level resolution (S3)
# ---------------------------------------------------------------------------

# Element faces S1..Sn as 0-based node indices, wound so that the normal of
# the corner triangle points out of a positively oriented element.
#
# Tetrahedra (CalculiX manual, "Four-node tetrahedral element (C3D4 and
# F3D4)" and "Ten-node tetrahedral element (C3D10 and F3D10)", 1-based):
#   face 1: 1-2-3, face 2: 1-4-2, face 3: 2-4-3, face 4: 3-4-1
# (the same node sets as core/mesh.TET_FACES). The C3D10 has the same four
# faces; each carries the three mid-edge nodes of its corner edges. OptiFEM
# holds C3D10 in the CalculiX node order (core/mesh.GMSH_TO_CCX, T-230):
# 1-based nodes 5..10 on the edges 1-2, 2-3, 3-1, 1-4, 2-4, 3-4.
TET_CORNER_FACES = ((0, 2, 1), (0, 1, 3), (1, 2, 3), (2, 0, 3))
C3D10_EDGE_NODES = {
    frozenset((0, 1)): 4, frozenset((1, 2)): 5, frozenset((2, 0)): 6,
    frozenset((0, 3)): 7, frozenset((1, 3)): 8, frozenset((2, 3)): 9,
}


def _quadratic_tet_faces(corner_faces=TET_CORNER_FACES):
    """(a, b, c, mid ab, mid bc, mid ca) for every corner face (a, b, c)."""
    faces = []
    for a, b, c in corner_faces:
        faces.append((a, b, c) + tuple(C3D10_EDGE_NODES[frozenset(edge)]
                                       for edge in ((a, b), (b, c), (c, a))))
    return tuple(faces)


FACE_NODES = {
    "C3D8": ((0, 1, 2, 3), (4, 7, 6, 5), (0, 4, 5, 1),
             (1, 5, 6, 2), (2, 6, 7, 3), (3, 7, 4, 0)),
    "C3D4": TET_CORNER_FACES,
    # T-231 (G-111): was a 6-face table with indices up to 15 (IndexError
    # for every 10-node element). Now ((0, 2, 1, 6, 5, 4), (0, 1, 3, 4, 8, 7),
    # (1, 2, 3, 5, 9, 8), (2, 0, 3, 6, 7, 9)).
    "C3D10": _quadratic_tet_faces(),
}


class ContactResolveError(ValueError):
    pass


def _faces_of(element):
    return FACE_NODES.get(element.type, ())


def boundary_faces(mesh, element_ids):
    """Faces appearing exactly once in a part's element set, with owners."""
    counts = {}
    for element_id in sorted(element_ids):
        element = mesh.elements[element_id]
        for index, face in enumerate(_faces_of(element)):
            key = frozenset(element.nodes[node] for node in face)
            counts.setdefault(key, []).append((element_id, index + 1))
    return {face: owners[0] for face, owners in counts.items() if len(owners) == 1}


def boundary_nodes(mesh, element_ids):
    nodes = set()
    for face in boundary_faces(mesh, element_ids):
        nodes.update(face)
    return sorted(nodes)


class _KDTree:
    """Small deterministic 3D k-d tree with nearest-neighbour queries."""

    def __init__(self, points):
        self.points = list(points)
        self.root = self._build(self.points, 0)

    def _build(self, points, depth):
        if not points:
            return None
        axis = depth % 3
        points = sorted(points, key=lambda item: item[1][axis])
        middle = len(points) // 2
        return {"point": points[middle], "axis": axis,
                "left": self._build(points[:middle], depth + 1),
                "right": self._build(points[middle + 1:], depth + 1)}

    def nearest(self, target, limit=float("inf")):
        best = [None, limit * limit]

        def walk(node):
            if node is None:
                return
            point = node["point"]
            delta = [point[1][i] - target[i] for i in range(3)]
            distance = sum(value * value for value in delta)
            if distance < best[1]:
                best[0], best[1] = point, distance
            axis = node["axis"]
            if target[axis] <= point[1][axis]:
                near, far = node["left"], node["right"]
            else:
                near, far = node["right"], node["left"]
            walk(near)
            if delta[axis] * delta[axis] < best[1]:
                walk(far)

        walk(self.root)
        return best[0], best[1] ** 0.5


def _coords(mesh, node_id):
    node = mesh.nodes[node_id]
    return (node.x, node.y, node.z)


def mesh_proximity(mesh_a, mesh_b, tolerance=DEFAULT_TOLERANCE,
                   set_a=None, set_b=None):
    """Boundary-node pairs within tolerance plus the derived element faces."""
    ids_a = set(set_a) if set_a is not None else set(mesh_a.elements)
    ids_b = set(set_b) if set_b is not None else set(mesh_b.elements)
    nodes_a = boundary_nodes(mesh_a, ids_a)
    nodes_b = boundary_nodes(mesh_b, ids_b)
    if not nodes_a or not nodes_b:
        raise ContactResolveError("boundary node set is empty for one part")
    tree = _KDTree([(node_id, _coords(mesh_b, node_id)) for node_id in nodes_b])
    pairs = []
    for node_a in nodes_a:
        match, distance = tree.nearest(_coords(mesh_a, node_a), tolerance)
        if match is not None and distance <= tolerance:
            pairs.append((node_a, match[0], distance))
    pairs.sort(key=lambda item: (item[0], item[1]))
    used_a = {pair[0] for pair in pairs}
    used_b = {pair[1] for pair in pairs}
    faces = {}
    for label, mesh, ids, used in (("a", mesh_a, ids_a, used_a),
                                  ("b", mesh_b, ids_b, used_b)):
        owner = boundary_faces(mesh, ids)
        selected = set()
        for face, entry in owner.items():
            element_id, face_index = entry
            element = mesh.elements[element_id]
            if any(node in used for node in element.nodes):
                selected.add((element_id, face_index))
        faces[label] = sorted(selected)
    return {"node_pairs": pairs,
            "faces_a": faces["a"],
            "faces_b": faces["b"],
            "min_distance": min((pair[2] for pair in pairs), default=None)}


@dataclass
class ResolvedContact:
    a: str
    b: str
    type: str
    master: str
    slave: str
    faces_master: List[tuple]
    faces_slave: List[tuple]
    friction: Optional[float]
    node_pairs: List[tuple]
    # T-243 (G-125): ties only. `tie` holds the geometric interface of both
    # sides ({"a": {...}, "b": {...}, "tolerance": mm}); plan_ties() picks the
    # roles and the final node-based slave set for the whole model.
    tie: Optional[dict] = None
    slave_nodes: List[int] = field(default_factory=list)
    tie_log: Optional[dict] = None

    def to_dict(self):
        data = {"a": self.a, "b": self.b, "type": self.type,
                "master": self.master, "slave": self.slave,
                "faces_master": list(self.faces_master),
                "faces_slave": list(self.faces_slave),
                "friction": self.friction,
                "node_pairs": [list(pair) for pair in self.node_pairs]}
        if self.tie is not None:
            data["slave_nodes"] = list(self.slave_nodes)
            data["tie_log"] = dict(self.tie_log or {})
        return data


def resolve(doc, graph, meshes, materials=None, overrides=None,
            tolerance=DEFAULT_REVIEW, threshold=DEFAULT_MIN_CONFIDENCE):
    """Map accepted proposals to master/slave face sets; never skip silently."""
    overrides = overrides or []
    friction_by_pair = {}
    for override in overrides:
        key = tuple(sorted((override.get("a"), override.get("b"))))
        if override.get("friction") is not None:
            friction_by_pair[key] = float(override["friction"])
    friction_by_material = {}
    for row in materials or []:
        if row.get("friction") is not None:
            friction_by_material[row.get("name")] = float(row["friction"])

    by_name = {ref.name: ref for ref in parts_mod.list_solids(doc)}
    resolved = []
    for pair in graph.pairs:
        if pair.type == "ignore" or pair.confidence < threshold:
            continue
        for name in (pair.a, pair.b):
            if name not in by_name:
                raise ContactResolveError("part %r is not in the document" % name)
            if name not in meshes:
                raise ContactResolveError("part %r has no mesh" % name)
        mesh_a, mesh_b = meshes[pair.a], meshes[pair.b]
        if pair.type == "tie":
            resolved.append(_resolve_tie(pair, mesh_a, mesh_b, overrides))
            continue
        proximity = mesh_proximity(mesh_a, mesh_b, tolerance)
        if not proximity["node_pairs"]:
            raise ContactResolveError(
                "no mesh nodes within %.3f mm for %s / %s"
                % (tolerance, pair.a, pair.b))
        # Master = the part with more boundary faces (larger surface), stable.
        if len(proximity["faces_a"]) >= len(proximity["faces_b"]):
            master, slave = pair.a, pair.b
            faces_master, faces_slave = proximity["faces_a"], proximity["faces_b"]
            material_slave = getattr(by_name[pair.b], "material", "") or ""
        else:
            master, slave = pair.b, pair.a
            faces_master, faces_slave = proximity["faces_b"], proximity["faces_a"]
            material_slave = getattr(by_name[pair.a], "material", "") or ""
        key = tuple(sorted((pair.a, pair.b)))
        for override in overrides:
            if tuple(sorted((override.get("a"), override.get("b")))) != key:
                continue
            allowed = {pair.evidence.face_a, pair.evidence.face_b, ""}
            for face in (override.get("face_a"), override.get("face_b")):
                if face and face not in allowed:
                    raise ContactResolveError(
                        "override face %r is not part of pair %s / %s"
                        % (face, pair.a, pair.b))
        friction = friction_by_pair.get(key)
        if friction is None:
            friction = friction_by_material.get(material_slave)
        resolved.append(ResolvedContact(
            a=pair.a, b=pair.b, type=pair.type, master=master, slave=slave,
            faces_master=faces_master, faces_slave=faces_slave,
            friction=friction, node_pairs=proximity["node_pairs"]))
    resolved.sort(key=lambda item: (item.a, item.b))
    return resolved


# ---------------------------------------------------------------------------
# Bonded (tie) interfaces for multi-part assemblies (T-243, G-125)
# ---------------------------------------------------------------------------
#
# Design (docs: evidence T-243 design.md):
# 1. Geometry, per tie pair (resolve -> tie_interface): a boundary face of one
#    part is on the shared surface when its centroid lies within a tight,
#    mesh-relative tolerance of the other part's boundary surface (exact
#    point-to-triangle distance) AND its outward normal opposes the normal of
#    that nearest face (dot <= TIE_NORMAL_DOT). A node is a candidate when it
#    belongs to such a face and is itself within the tolerance. Nothing is
#    taken from a fixed-radius node cloud any more.
# 2. Roles and global slave choice, for the whole model at once (plan_ties):
#    slave = the finer-meshed side (mean interface edge >= 10 % shorter),
#    else the softer side (lower E from the deck), else the first name. Ties
#    are planned largest first; a candidate slave node is dropped when it is
#    fixed by a boundary condition, already dependent in an earlier tie, or a
#    node of any tie's master surface. So every node is dependent at most
#    once, never a master node and never fixed. A tie that loses all its
#    slaves gets its roles swapped (T-244, G-131), then its blocking ties
#    are swapped; only if nothing connects the pair is it refused.
# 3. Cards: *TIE with a node-based slave surface (*NSET + *SURFACE,
#    TYPE=NODE) and an element-face master surface; CalculiX builds the MPCs.

TIE_TOLERANCE_FACTOR = 0.15   # x mean interface edge length (mm)
TIE_NORMAL_DOT = -0.5         # faces must face each other (angle > 120 deg)
TIE_POSITION_FACTOR = 2.0     # *TIE POSITION TOLERANCE = factor x tolerance
TIE_ROLE_RATIO = 0.9          # finer side when its edge < 0.9 x the other


def _fmt_mm(value):
    value = float(value)
    return format(value if value else 0.0, ".6g")


def _sub(p, q):
    return (p[0] - q[0], p[1] - q[1], p[2] - q[2])


def _dotv(p, q):
    return p[0] * q[0] + p[1] * q[1] + p[2] * q[2]


def _cross(p, q):
    return (p[1] * q[2] - p[2] * q[1], p[2] * q[0] - p[0] * q[2],
            p[0] * q[1] - p[1] * q[0])


def _norm(p):
    return _dotv(p, p) ** 0.5


def closest_point_triangle(p, a, b, c):
    """Closest point to p on triangle abc (Ericson, Real-Time Collision
    Detection, 5.1.5); returns (point, distance)."""
    ab, ac, ap = _sub(b, a), _sub(c, a), _sub(p, a)
    d1, d2 = _dotv(ab, ap), _dotv(ac, ap)
    if d1 <= 0.0 and d2 <= 0.0:
        q = a
    else:
        bp = _sub(p, b)
        d3, d4 = _dotv(ab, bp), _dotv(ac, bp)
        cp = _sub(p, c)
        d5, d6 = _dotv(ab, cp), _dotv(ac, cp)
        vc = d1 * d4 - d3 * d2
        vb = d5 * d2 - d1 * d6
        va = d3 * d6 - d5 * d4
        if d3 >= 0.0 and d4 <= d3:
            q = b
        elif d6 >= 0.0 and d5 <= d6:
            q = c
        elif vc <= 0.0 and d1 >= 0.0 and d3 <= 0.0:
            v = d1 / (d1 - d3)
            q = (a[0] + v * ab[0], a[1] + v * ab[1], a[2] + v * ab[2])
        elif vb <= 0.0 and d2 >= 0.0 and d6 <= 0.0:
            w = d2 / (d2 - d6)
            q = (a[0] + w * ac[0], a[1] + w * ac[1], a[2] + w * ac[2])
        elif va <= 0.0 and (d4 - d3) >= 0.0 and (d5 - d6) >= 0.0:
            w = (d4 - d3) / ((d4 - d3) + (d5 - d6))
            q = (b[0] + w * (c[0] - b[0]), b[1] + w * (c[1] - b[1]),
                 b[2] + w * (c[2] - b[2]))
        else:
            denom = va + vb + vc
            if denom == 0.0:
                q = a
            else:
                v, w = vb / denom, vc / denom
                q = (a[0] + ab[0] * v + ac[0] * w, a[1] + ab[1] * v + ac[1] * w,
                     a[2] + ab[2] * v + ac[2] * w)
    return q, _norm(_sub(p, q))


# Corner positions inside each FACE_NODES row (the first 3 for triangles,
# the first 4 for C3D8 quads).
_CORNERS = {"C3D4": 3, "C3D10": 3, "C3D8": 4}


class _Face:
    __slots__ = ("key", "nodes", "corners", "normal", "centroid", "edge")

    def __init__(self, key, nodes, corners, normal):
        self.key = key
        self.nodes = nodes
        self.corners = corners
        self.normal = normal
        count = float(len(corners))
        self.centroid = tuple(sum(c[i] for c in corners) / count for i in range(3))
        edges = [_norm(_sub(corners[i], corners[(i + 1) % len(corners)]))
                 for i in range(len(corners))]
        self.edge = sum(edges) / len(edges)

    def triangles(self):
        c = self.corners
        if len(c) == 3:
            return ((c[0], c[1], c[2]),)
        return ((c[0], c[1], c[2]), (c[0], c[2], c[3]))

    def distance(self, point):
        return min(closest_point_triangle(point, *tri)[1] for tri in self.triangles())


def surface_face_geometry(mesh, element_ids):
    """Boundary faces of a part as _Face objects with outward unit normals
    (oriented away from the element centroid, so the element's own winding
    does not matter)."""
    faces = []
    for key, (element_id, index) in sorted(
            boundary_faces(mesh, element_ids).items(), key=lambda item: item[1]):
        element = mesh.elements[element_id]
        row = _faces_of(element)[index - 1]
        corners_n = _CORNERS.get(element.type, 3)
        corners = [_coords(mesh, element.nodes[row[i]]) for i in range(corners_n)]
        if len(corners) == 4:
            normal = _cross(_sub(corners[2], corners[0]), _sub(corners[3], corners[1]))
        else:
            normal = _cross(_sub(corners[1], corners[0]), _sub(corners[2], corners[0]))
        length = _norm(normal) or 1.0
        normal = tuple(value / length for value in normal)
        corner_ids = element.nodes[:4] if element.type in ("C3D4", "C3D10") \
            else element.nodes[:8]
        pts = [_coords(mesh, nid) for nid in corner_ids]
        centre = tuple(sum(p[i] for p in pts) / len(pts) for i in range(3))
        if _dotv(normal, _sub(centre, corners[0])) > 0.0:
            normal = tuple(-value for value in normal)
        nodes = tuple(element.nodes[i] for i in row)
        faces.append(_Face((element_id, index), nodes, corners, normal))
    return faces


class _FaceGrid:
    """Uniform grid over faces (each face in every cell its bbox, grown by a
    margin, touches) for fast near-surface queries."""

    def __init__(self, faces, cell, margin):
        self.cell = float(cell)
        self.cells = {}
        for face in faces:
            lows = [min(c[i] for c in face.corners) - margin for i in range(3)]
            highs = [max(c[i] for c in face.corners) + margin for i in range(3)]
            lo = [int((v // self.cell)) for v in lows]
            hi = [int((v // self.cell)) for v in highs]
            for i in range(lo[0], hi[0] + 1):
                for j in range(lo[1], hi[1] + 1):
                    for k in range(lo[2], hi[2] + 1):
                        self.cells.setdefault((i, j, k), []).append(face)

    def near(self, point):
        key = tuple(int(point[i] // self.cell) for i in range(3))
        return self.cells.get(key, ())

    def nearest(self, point, limit):
        best, best_d = None, float(limit)
        for face in self.near(point):
            d = face.distance(point)
            if d <= best_d:
                best, best_d = face, d
        return best, best_d


def _interface_side(faces, other_grid, tolerance, mesh):
    """Faces of one side on the shared surface, and their candidate nodes."""
    selected = []
    nodes = set()
    for face in faces:
        nearest, distance = other_grid.nearest(face.centroid, tolerance)
        if nearest is None or _dotv(face.normal, nearest.normal) > TIE_NORMAL_DOT:
            continue
        selected.append(face)
    checked = {}
    for face in selected:
        for nid in face.nodes:
            if nid not in checked:
                point = _coords(mesh, nid)
                nearest, distance = other_grid.nearest(point, tolerance)
                checked[nid] = nearest is not None
            if checked[nid]:
                nodes.add(nid)
    edge = (sum(face.edge for face in selected) / len(selected)) if selected else 0.0
    return {"faces": sorted(face.key for face in selected),
            "nodes": sorted(nodes),
            "face_nodes": sorted({nid for face in selected for nid in face.nodes}),
            "edge": edge}


def tie_interface(mesh_a, mesh_b, tolerance=None, set_a=None, set_b=None,
                  gap=0.0):
    """The bonded interface between two part meshes: for each side the
    boundary faces on the shared surface, their candidate (slave) nodes and
    the mean edge length there. The tolerance is mesh-relative:
    TIE_TOLERANCE_FACTOR x the mean boundary edge length near the other part
    (plus the B-rep gap when the parts do not quite touch)."""
    ids_a = set(set_a) if set_a is not None else set(mesh_a.elements)
    ids_b = set(set_b) if set_b is not None else set(mesh_b.elements)
    faces_a = surface_face_geometry(mesh_a, ids_a)
    faces_b = surface_face_geometry(mesh_b, ids_b)
    if not faces_a or not faces_b:
        raise ContactResolveError("boundary face set is empty for one part")
    edge_all = sorted(face.edge for face in faces_a + faces_b)
    typical = edge_all[len(edge_all) // 2] or 1.0
    if tolerance is None:
        tolerance = max(TIE_TOLERANCE_FACTOR * typical, 1.5 * float(gap or 0.0))
    tolerance = float(tolerance)
    # Only faces near the other part's bounding box are worth testing.
    def bbox(faces):
        return ([min(c[i] for f in faces for c in f.corners) - tolerance for i in range(3)],
                [max(c[i] for f in faces for c in f.corners) + tolerance for i in range(3)])

    def inside(face, box):
        return all(box[0][i] <= face.centroid[i] + face.edge and
                   face.centroid[i] - face.edge <= box[1][i] for i in range(3))
    box_a, box_b = bbox(faces_a), bbox(faces_b)
    near_a = [face for face in faces_a if inside(face, box_b)]
    near_b = [face for face in faces_b if inside(face, box_a)]
    cell = max(2.0 * typical, 4.0 * tolerance)
    grid_a = _FaceGrid(near_a, cell, tolerance)
    grid_b = _FaceGrid(near_b, cell, tolerance)
    side_a = _interface_side(near_a, grid_b, tolerance, mesh_a)
    side_b = _interface_side(near_b, grid_a, tolerance, mesh_b)
    return {"a": side_a, "b": side_b, "tolerance": tolerance,
            "position_tolerance": TIE_POSITION_FACTOR * tolerance,
            "typical_edge": typical}


def _resolve_tie(pair, mesh_a, mesh_b, overrides):
    key = tuple(sorted((pair.a, pair.b)))
    for override in overrides or []:
        if tuple(sorted((override.get("a"), override.get("b")))) != key:
            continue
        allowed = {pair.evidence.face_a, pair.evidence.face_b, ""}
        for face in (override.get("face_a"), override.get("face_b")):
            if face and face not in allowed:
                raise ContactResolveError(
                    "override face %r is not part of pair %s / %s"
                    % (face, pair.a, pair.b))
    interface = tie_interface(mesh_a, mesh_b, gap=pair.evidence.distance)
    if not interface["a"]["faces"] or not interface["b"]["faces"]:
        raise ContactResolveError(
            "tie %s / %s: no boundary faces face each other within %.3f mm "
            "(faces: %s %d, %s %d)" % (pair.a, pair.b, interface["tolerance"],
                                       pair.a, len(interface["a"]["faces"]),
                                       pair.b, len(interface["b"]["faces"])))
    # Provisional roles (finer side slave); plan_ties() decides for the model.
    slave_side = "a" if _finer(interface["a"]["edge"], interface["b"]["edge"]) else "b"
    master_side = "b" if slave_side == "a" else "a"
    names = {"a": pair.a, "b": pair.b}
    return ResolvedContact(
        a=pair.a, b=pair.b, type="tie", master=names[master_side],
        slave=names[slave_side], faces_master=interface[master_side]["faces"],
        faces_slave=interface[slave_side]["faces"], friction=None, node_pairs=[],
        tie=interface, slave_nodes=[])


def _finer(edge_first, edge_second):
    return bool(edge_first and edge_second and
                edge_first < TIE_ROLE_RATIO * edge_second)


def choose_tie_roles(item, moduli=None):
    """(slave_side, reason) for a tie: finer mesh, else softer, else name."""
    moduli = moduli or {}
    edge_a, edge_b = item.tie["a"]["edge"], item.tie["b"]["edge"]
    if _finer(edge_a, edge_b):
        return "a", "finer mesh"
    if _finer(edge_b, edge_a):
        return "b", "finer mesh"
    e_a, e_b = moduli.get(item.a), moduli.get(item.b)
    if e_a is not None and e_b is not None and e_a != e_b:
        return ("a", "softer") if e_a < e_b else ("b", "softer")
    return "a", "name order"


def _assign_slaves(ties, names, roles, fixed):
    """One planning pass for fixed roles. Returns (plan, None) on success or
    (None, failure) where failure describes the first tie left without any
    slave node."""
    master_owner = {}
    for item in ties:
        other = roles[id(item)][1]
        for nid in item.tie[other]["face_nodes"]:
            master_owner.setdefault(nid, set()).add(id(item))
    order = sorted(ties, key=lambda item: (-len(item.tie[roles[id(item)][0]]["nodes"]),
                                           item.a, item.b))
    dependent = {}
    plan = {}
    for item in order:
        side = roles[id(item)][0]
        candidates = item.tie[side]["nodes"]
        keep, dropped = [], {"fixed": 0, "dependent": 0, "master": 0}
        blockers = set()
        for nid in candidates:
            if nid in fixed:
                dropped["fixed"] += 1
            elif nid in dependent:
                dropped["dependent"] += 1
                blockers.add(dependent[nid])
            elif nid in master_owner and master_owner[nid] - {id(item)}:
                dropped["master"] += 1
                blockers.update(master_owner[nid] - {id(item)})
            elif nid in master_owner:
                # On this tie's own master surface (both sides share it).
                dropped["master"] += 1
            else:
                keep.append(nid)
                dependent[nid] = id(item)
        if not keep:
            return None, {"item": item, "candidates": len(candidates),
                          "dropped": dropped, "blockers": blockers,
                          "slave": item.a if side == "a" else item.b}
        plan[id(item)] = (keep, dropped, len(candidates))
    return plan, None


def _set_roles(item, side, other):
    part = {"a": item.a, "b": item.b}
    item.slave, item.master = part[side], part[other]
    item.faces_slave = list(item.tie[side]["faces"])
    item.faces_master = list(item.tie[other]["faces"])


def plan_ties(resolved, fixed_nodes=(), moduli=None, log=None):
    """Choose roles and slave nodes of all ties of a model together (G-125).

    Afterwards every tie has slave_nodes and tie_log; each node is a slave in
    at most one tie, never a node of any tie's master surface and never fixed.

    T-244 (G-131): when a tie would lose all its slave nodes (they lie on
    another tie's master surface, are already dependent or are fixed), its
    master/slave roles are swapped and the model is planned again (each tie
    swaps at most once). If the pair is still empty, the ties that block it
    are swapped one at a time. Only when no combination leaves the pair
    connected is ContactResolveError raised, naming the pair and both
    orientations. No node is ever made dependent twice.
    Returns the summary dict."""
    import sys
    fixed = set(int(node) for node in (fixed_nodes or ()))
    ties = [item for item in resolved
            if item.type == "tie" and getattr(item, "tie", None) is not None]
    if not ties:
        return {"ties": 0}
    names = {id(item): "CT_%d" % (resolved.index(item) + 1) for item in ties}
    roles = {}
    for item in ties:
        side, reason = choose_tie_roles(item, moduli)
        other = "b" if side == "a" else "a"
        roles[id(item)] = (side, other, reason)
    original = dict(roles)

    def flipped(current, key, why):
        side, other, reason = current[key]
        updated = dict(current)
        updated[key] = (other, side, "swapped: %s" % why)
        return updated

    def describe(failure):
        item = failure["item"]
        dropped = failure["dropped"]
        return ("slave %s lost all %d node(s): %d fixed by a boundary condition, "
                "%d already dependent in another tie, %d on another tie's master "
                "surface%s" % (failure["slave"], failure["candidates"], dropped["fixed"],
                               dropped["dependent"], dropped["master"],
                               (" (%s)" % ", ".join(sorted(names[b] for b in failure["blockers"]))
                                if failure["blockers"] else "")))

    history = {}
    plan, failure = _assign_slaves(ties, names, roles, fixed)
    # 1. Swap the roles of the tie that lost all its slaves (once per tie).
    swapped_once = set()
    while failure is not None:
        key = id(failure["item"])
        history.setdefault(key, []).append(describe(failure))
        if key in swapped_once:
            break
        swapped_once.add(key)
        roles = flipped(roles, key, "%s had no free slave node" % failure["slave"])
        plan, failure = _assign_slaves(ties, names, roles, fixed)
    # 2. Fallback: swap a blocking tie as well (no node merge, no double
    #    dependency); keep the first combination that plans the whole model.
    if failure is not None:
        stuck = id(failure["item"])
        blockers = set(failure["blockers"])
        restored = dict(roles)
        restored[stuck] = original[stuck]
        for base in (roles, restored):
            candidates = set(blockers)
            alt_plan, alt_failure = _assign_slaves(ties, names, base, fixed)
            if alt_failure is not None:
                candidates |= alt_failure["blockers"]
            for blocker in sorted(candidates - {stuck}, key=lambda b: names[b]):
                trial = flipped(base, blocker, "frees slave nodes for %s" % names[stuck])
                trial_plan, trial_failure = _assign_slaves(ties, names, trial, fixed)
                if trial_failure is None:
                    roles, plan, failure = trial, trial_plan, None
                    break
            if failure is None:
                break
    if failure is not None:
        item = failure["item"]
        key = id(item)
        tried = history.get(key, []) + [describe(failure)]
        raise ContactResolveError(
            "tie %s (%s / %s) cannot be connected: %s; swapping its master/slave roles "
            "and swapping the blocking ties did not leave it any free slave node; "
            "change the contact to 'contact' or 'ignore', refine the mesh, or move "
            "the fixture off the interface"
            % (names[key], item.a, item.b, "; then ".join(dict.fromkeys(tried))))

    totals = {"candidates": 0, "slaves": 0, "fixed": 0, "dependent": 0, "master": 0}
    order = sorted(ties, key=lambda item: (-len(item.tie[roles[id(item)][0]]["nodes"]),
                                           item.a, item.b))
    for item in order:
        side, other, reason = roles[id(item)]
        _set_roles(item, side, other)
        name = names[id(item)]
        keep, dropped, candidates = plan[id(item)]
        item.slave_nodes = keep
        master_face_nodes = len(item.tie[other]["face_nodes"])
        line = ("tie %s %s/%s: slave %s (%s) %d of %d node(s), master %s %d face(s) "
                "%d node(s); dropped %d fixed, %d dependent elsewhere, %d on a "
                "master surface; tolerance %s mm"
                % (name, item.a, item.b, item.slave, reason, len(keep),
                   candidates, item.master, len(item.faces_master),
                   master_face_nodes, dropped["fixed"], dropped["dependent"],
                   dropped["master"], _fmt_mm(item.tie["tolerance"])))
        item.tie_log = {"name": name, "slave": item.slave, "master": item.master,
                        "reason": reason, "candidates": candidates,
                        "slaves": len(keep), "master_faces": len(item.faces_master),
                        "master_nodes": master_face_nodes,
                        "dropped": dict(dropped),
                        "swapped": reason.startswith("swapped"),
                        "tolerance": item.tie["tolerance"], "line": line}
        totals["candidates"] += candidates
        totals["slaves"] += len(keep)
        for key in dropped:
            totals[key] += dropped[key]
        print("contacts: %s" % line, file=log or sys.stderr)
    swapped_names = sorted((names[key] for key in roles
                            if roles[key][2].startswith("swapped")),
                           key=lambda name: int(name.split("_")[1]))
    summary = dict(totals, ties=len(ties), swapped=swapped_names)
    print("contacts: ties %d, slave nodes %d of %d candidates; dropped %d fixed, "
          "%d dependent elsewhere, %d on a master surface%s"
          % (len(ties), totals["slaves"], totals["candidates"], totals["fixed"],
             totals["dependent"], totals["master"],
             ("; roles swapped: %s" % ", ".join(swapped_names)) if swapped_names else ""),
          file=log or sys.stderr)
    return summary


def _deck_blocks(deck_text):
    """(keyword line, [data lines]) per card; comments skipped."""
    blocks = []
    for raw in deck_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("**"):
            continue
        if line.startswith("*"):
            blocks.append((line, []))
        elif blocks:
            blocks[-1][1].append(line)
    return blocks


def _card_param(keyword, name):
    for item in keyword.split(",")[1:]:
        if "=" in item:
            key, value = item.split("=", 1)
            if key.strip().upper() == name:
                return value.strip()
    return None


def parse_deck_constraints(deck_text):
    """Fixed nodes (*BOUNDARY), node sets, part moduli (*SOLID SECTION +
    *ELASTIC first value) and tie surfaces of a CalculiX deck."""
    nsets, elastic, sections = {}, {}, {}
    fixed = set()
    surfaces, ties = {}, []
    material = None
    for keyword, data in _deck_blocks(deck_text):
        upper = keyword.upper()
        if upper.startswith("*NSET"):
            name = _card_param(keyword, "NSET")
            target = nsets.setdefault(name, set())
            for line in data:
                for item in line.split(","):
                    item = item.strip()
                    if item.lstrip("-").isdigit():
                        target.add(int(item))
                    elif item in nsets:
                        target.update(nsets[item])
        elif upper.startswith("*MATERIAL"):
            material = _card_param(keyword, "NAME")
        elif upper.startswith("*ELASTIC") and material and data:
            try:
                elastic[material] = float(data[0].split(",")[0])
            except ValueError:
                pass
        elif upper.startswith("*SOLID SECTION"):
            sections[_card_param(keyword, "ELSET")] = _card_param(keyword, "MATERIAL")
        elif upper.startswith("*BOUNDARY"):
            for line in data:
                first = line.split(",")[0].strip()
                if first.isdigit():
                    fixed.add(int(first))
                elif first in nsets:
                    fixed.update(nsets[first])
        elif upper.startswith("*SURFACE"):
            name = _card_param(keyword, "NAME")
            kind = (_card_param(keyword, "TYPE") or "ELEMENT").upper()
            surfaces[name] = {"type": kind, "rows": list(data)}
        elif upper.startswith("*TIE"):
            for line in data:
                parts = [item.strip() for item in line.split(",")]
                if len(parts) >= 2:
                    ties.append({"name": _card_param(keyword, "NAME"),
                                 "slave": parts[0], "master": parts[1]})
    moduli = {part: elastic.get(name) for part, name in sections.items()
              if elastic.get(name) is not None}
    return {"fixed_nodes": fixed, "nsets": nsets, "moduli": moduli,
            "surfaces": surfaces, "ties": ties}


def tie_dependency_report(deck_text, elements=None):
    """Audit a deck's *TIE cards: nodes dependent more than once, slave nodes
    that are master-surface nodes of any tie, and fixed slave nodes. Element
    connectivity is read from the deck unless `elements` ({id: node tuple,
    type}) is given."""
    info = parse_deck_constraints(deck_text)
    if elements is None:
        elements = {}
        etype = None
        for keyword, data in _deck_blocks(deck_text):
            if keyword.upper().startswith("*ELEMENT"):
                etype = (_card_param(keyword, "TYPE") or "").upper()
                for line in data:
                    values = [int(v) for v in line.split(",") if v.strip()]
                    elements[values[0]] = (etype, tuple(values[1:]))
    slave_count, master_nodes = {}, set()
    for tie in info["ties"]:
        slave = info["surfaces"].get(tie["slave"]) or {}
        master = info["surfaces"].get(tie["master"]) or {}
        nodes = set()
        if slave.get("type") == "NODE":
            for row in slave.get("rows", []):
                for item in row.split(","):
                    item = item.strip()
                    if item.isdigit():
                        nodes.add(int(item))
                    elif item in info["nsets"]:
                        nodes.update(info["nsets"][item])
        else:
            nodes = _surface_nodes(slave.get("rows", []), elements)
        for nid in nodes:
            slave_count[nid] = slave_count.get(nid, 0) + 1
        master_nodes.update(_surface_nodes(master.get("rows", []), elements))
    slaves = set(slave_count)
    return {"ties": len(info["ties"]), "slave_nodes": len(slaves),
            "multi_slave": sorted(n for n, c in slave_count.items() if c > 1),
            "slave_also_master": sorted(slaves & master_nodes),
            "slave_fixed": sorted(slaves & info["fixed_nodes"])}


def _surface_nodes(rows, elements):
    nodes = set()
    for row in rows:
        parts = [item.strip() for item in row.split(",")]
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        etype, conn = elements.get(int(parts[0]), ("", ()))
        table = FACE_NODES.get(etype, ())
        index = int(parts[1].upper().lstrip("S")) - 1
        if 0 <= index < len(table):
            nodes.update(conn[i] for i in table[index])
    return nodes


def _surface(name, faces):
    lines = ["*SURFACE, NAME=%s, TYPE=ELEMENT" % name]
    for element_id, face_index in faces:
        lines.append("%d, S%d" % (element_id, face_index))
    return lines


def _node_surface(name, nodes):
    """Node-based slave surface: an NSET and a *SURFACE, TYPE=NODE on it."""
    lines = ["*NSET, NSET=%s_N" % name]
    ids = sorted(int(node) for node in nodes)
    for start in range(0, len(ids), 16):
        lines.append(", ".join(str(node) for node in ids[start:start + 16]))
    lines.append("*SURFACE, NAME=%s, TYPE=NODE" % name)
    lines.append("%s_N" % name)
    return lines


def contact_cards(resolved, penalty=50.0, prefix="CT"):
    """Emit *SURFACE plus *CONTACT PAIR / *TIE cards for a resolved graph."""
    lines = []
    for index, item in enumerate(resolved, 1):
        name = "%s_%d" % (prefix, index)
        master_surface = "%s_MASTER" % name
        slave_surface = "%s_SLAVE" % name
        if item.type == "tie" and getattr(item, "tie", None) is not None:
            # T-243 (G-125): element-face master, node-based slave chosen
            # globally by plan_ties (each node dependent at most once).
            if not item.slave_nodes:
                raise ContactResolveError(
                    "tie %s (%s / %s) has no slave nodes; run plan_ties first"
                    % (name, item.a, item.b))
            log = item.tie_log or {}
            if log.get("line"):
                lines.append("** %s" % log["line"])
            lines.extend(_surface(master_surface, item.faces_master))
            lines.extend(_node_surface(slave_surface, item.slave_nodes))
            # ADJUST=NO: CalculiX would otherwise move every slave node onto
            # the faceted master; on curved order-2 faces (bent joint, 8 mm,
            # sleeve bores) that inverted C3D10 elements ("nonpositive
            # jacobian", T-243). The MPC uses the projection either way.
            lines.append("*TIE, NAME=%s, POSITION TOLERANCE=%s, ADJUST=NO"
                         % (name, _fmt_mm(item.tie.get("position_tolerance")
                                          or 2.0 * item.tie["tolerance"])))
            lines.append("%s, %s" % (slave_surface, master_surface))
            continue
        lines.extend(_surface(master_surface, item.faces_master))
        lines.extend(_surface(slave_surface, item.faces_slave))
        if item.type == "tie":
            lines.append("*TIE, NAME=%s" % name)
            lines.append("%s, %s" % (slave_surface, master_surface))
            continue
        interaction = "%s_INT" % name
        lines.append("*CONTACT PAIR, INTERACTION=%s, TYPE=SURFACE TO SURFACE"
                     % interaction)
        lines.append("%s, %s" % (slave_surface, master_surface))
        lines.append("*SURFACE INTERACTION, NAME=%s" % interaction)
        lines.append("*SURFACE BEHAVIOR, PRESSURE-OVERCLOSURE=LINEAR")
        lines.append("%s" % penalty)
        if item.friction:
            lines.append("*FRICTION")
            lines.append("%s" % item.friction)
    return lines


def inject_contacts(deck_text, resolved, penalty=50.0, fixed_nodes=None,
                    log=None):
    """Insert contact model data before the first *STEP; no-op when empty.

    T-243 (G-125): when the model has ties, all of them are planned together
    first (plan_ties): the fixed nodes and the part stiffnesses are read from
    this deck's *BOUNDARY, *SOLID SECTION and *ELASTIC cards."""
    if any(item.type == "tie" and getattr(item, "tie", None) is not None
           for item in resolved):
        info = parse_deck_constraints(deck_text)
        if fixed_nodes is None:
            fixed_nodes = info["fixed_nodes"]
        plan_ties(resolved, fixed_nodes, info["moduli"], log=log)
    cards = contact_cards(resolved, penalty)
    if not cards:
        return deck_text
    lines = deck_text.splitlines()
    for index, line in enumerate(lines):
        if line.strip().upper().startswith("*STEP"):
            return chr(10).join(lines[:index] + cards + lines[index:]) + chr(10)
    return deck_text.rstrip(chr(10)) + chr(10) + chr(10).join(cards) + chr(10)


def check_after_solve(result):
    """Post-solve contact checks: resultant, penetration, reaction moment."""
    applied = float(result.get("applied_load", 0.0) or 0.0)
    axis = int(result.get("load_axis", 2))
    reaction = list(result.get("reaction") or [0.0, 0.0, 0.0])
    resultant = abs(float(reaction[axis])) if len(reaction) > axis else 0.0
    percent = (resultant / applied * 100.0) if applied else 0.0
    load_ok = applied > 0 and abs(percent - 100.0) <= 2.0

    node_pairs = result.get("node_pairs") or []
    displacements = result.get("displacements") or {}
    coordinates = result.get("coordinates") or {}
    normal = list(result.get("normal") or (0.0, 0.0, 1.0))
    penetration = 0.0
    for node_a, node_b in node_pairs:
        ua = displacements.get(node_a, (0.0, 0.0, 0.0))
        ub = displacements.get(node_b, (0.0, 0.0, 0.0))
        approach = sum((ua[i] - ub[i]) * normal[i] for i in range(3))
        gap = 0.0
        if node_a in coordinates and node_b in coordinates:
            gap = sum((coordinates[node_b][i] - coordinates[node_a][i]) * normal[i]
                      for i in range(3))
        penetration = max(penetration, approach - gap)
    element_size = float(result.get("element_size", 1.0) or 1.0)
    penetration_limit = max(0.05, 0.01 * element_size)
    penetration_ok = penetration <= penetration_limit

    moment = result.get("reaction_moment") or (0.0, 0.0, 0.0)
    moment_magnitude = sum(float(value) ** 2 for value in moment) ** 0.5
    moment_limit = 0.01 * applied * max(element_size, 1.0) if applied else 0.0
    moment_ok = moment_magnitude <= moment_limit
    if result.get("expected_moment") is not None:
        expected = float(result["expected_moment"])
        moment_ok = abs(moment_magnitude - expected) <= 0.05 * max(abs(expected), 1.0)

    checks = {
        "contact_resultant": resultant,
        "percent_of_applied": percent,
        "resultant_ok": load_ok,
        "max_penetration_mm": penetration,
        "penetration_limit_mm": penetration_limit,
        "penetration_ok": penetration_ok,
        "reaction_moment": list(moment),
        "reaction_moment_limit": moment_limit,
        "moment_ok": moment_ok,
        "pairs_checked": len(node_pairs),
    }
    checks["ok"] = bool(load_ok and penetration_ok and moment_ok)
    checks["reasons"] = [name for name, flag in (
        ("resultant outside 2% of applied load", not load_ok),
        ("penetration above limit", not penetration_ok),
        ("reaction moment above limit", not moment_ok)) if flag]
    return checks


__all__ = ["FACE_NODES", "TET_CORNER_FACES", "C3D10_EDGE_NODES",
           "boundary_faces", "boundary_nodes", "mesh_proximity", "resolve",
           "contact_cards", "inject_contacts", "ContactResolveError",
           "tie_interface", "plan_ties", "choose_tie_roles",
           "parse_deck_constraints", "tie_dependency_report",
           "surface_face_geometry", "closest_point_triangle",
           "CONTACT_TYPES", "DEFAULT_TOLERANCE", "DEFAULT_REVIEW",
           "DEFAULT_MIN_CONFIDENCE", "ContactEvidence", "ContactPair",
           "ContactGraph", "distance_between", "overlap_volume", "classify",
           "propose_pairs"]
