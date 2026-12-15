"""B-007 (T-247): smoothed stress measures per part and per-part limits.

The raw nodal peak von Mises of a part is mesh-dependent wherever the model is
singular: at the edge of a bonded (tied) or contact interface that ends on a
free surface, at a rigid fixed face and at a face that carries the load as
nodal forces. Refining the mesh there makes the peak grow without bound. This
module computes, from a run's deck (job.inp, core.extract.parse_deck) and its
nodal stresses (job.frd), per part:

* raw -- the peak nodal von Mises (as T-238), with its node and location.
* M1  -- "peak away from singular edges": the peak nodal von Mises over the
         part's nodes that are farther than d from every singular zone the
         part owns. Zones:
           (a) tie/contact edges: the boundary edges of the part's interface
               region (the union of every tie/contact surface of the part)
               where the interface ends on a free surface;
           (b) the fixed-support face(s): the part's external faces whose
               corner nodes are all in *BOUNDARY;
           (c) the load face(s): the part's external faces whose corner nodes
               are all in *CLOAD.
         Bolt-hole surfaces and other real concentrations are kept: they are a
         zone only where they are a tie/contact boundary edge.
         d per zone = max(2 x local mean element edge, wall thickness of the
         part owning the zone), or a fixed d_mm (study override).
         T-250 (G-140): a tie edge that is the rim of a HOLE BORE (a
         cylindrical tie surface lying inside the part, e.g. a plate's bolt
         hole tied to a sleeve) is a 'hole rim' zone with d = 2 x local mean
         element edge and NO wall-thickness floor, so the hole concentration
         beyond d is judged by M1. Each part also reports its hole-rim value
         (peak outside d within 2 d of a rim).
         * local mean element edge: the mean corner-to-corner edge length of
           the part's elements that touch the zone;
         * wall thickness: the part's thin dimension t = 2 V / S (V the part's
           mesh volume, S its external surface area). It is exact for a tube
           wall and for a plate (t), gives the radius for a solid round bar,
           depends only on the geometry (it converges with the mesh) and needs
           no search.
* M2  -- the 99.5th volume-weighted percentile of the part's nodal von Mises:
         each node carries the volume share of the part's elements around it
         (element volume / nodes per element).

Each part also records the excluded node fraction (a warning above 30 %). A
part whose nodes are ALL inside its zones has no M1; it is reported as such
('fully excluded') and its M2 stands in for the limit check, with the note
(never a silent default).

The limit per part (optimization.stress_limit):
  {"kind": "per_part_fos", "fos": F} -> yield of the part's material / F
  (core.materials.part_yields, the T-238 rule); a part without a yield is
  not checked and is named.
  {"kind": "single", "mpa": X} (or the legacy optimization.limits.
  max_stress_mpa) -> one limit for every part.

numpy is used (FreeCAD, the runner image and the host ship it). Pure: no
FreeCAD, no Qt.
"""

import math

try:  # pragma: no cover - import guard
    import numpy as np
except Exception:  # pragma: no cover
    np = None

KIND_RAW = "raw"
KIND_M1 = "peak_away_from_edges"
KIND_M2 = "percentile"
KINDS = (KIND_M1, KIND_M2, KIND_RAW)
KIND_TITLES = {KIND_M1: "Peak away from edges", KIND_M2: "99.5th percentile",
               KIND_RAW: "Raw peak"}
KIND_SHORT = {KIND_M1: "M1", KIND_M2: "M2", KIND_RAW: "raw"}
LIMIT_SINGLE = "single"
LIMIT_FOS = "per_part_fos"
LIMIT_KINDS = (LIMIT_FOS, LIMIT_SINGLE)
DEFAULT_P = 99.5
D_FACTOR = 2.0
DEFAULT_FOS = 2.0
WARN_EXCLUDED = 0.30
HOLE_EDGES = 4
AUTO = "auto"
# VERSION is the scoring-signature version (unchanged: solved rows stay
# reusable); CHECK_VERSION is the version of a computed stress check.
# T-250 (G-140): 2 = hole rims (tie edges of a hole bore) with d = 2 x the
# local element size, no wall-thickness floor; a stored check of version 1
# is recomputed where the raw files are.
VERSION = 1
CHECK_VERSION = 2
HOLE_RIM = "hole rim"
OLD_RULE_TEXT = ("stress check computed with the T-247 rule (hole rims with the "
                 "wall-thickness floor); rescore where job.inp/job.frd are")
# Bore detection (bore_patch): normals within 1 % of the axis plane, a fan
# of at least 0.08 (a ~60 degree arc), >= 80 % of the area facing the axis,
# radii within 20 %; patches split at creases sharper than ~65 degrees.
BORE_AXIS_TOL = 0.01
BORE_FAN_MIN = 0.08
BORE_CONCAVE_MIN = 0.8
BORE_RADIUS_TOL = 0.2
BORE_CREASE_COS = 0.42
# The hole-rim value of a part: its peak nodal von Mises outside d and
# within HOLE_RIM_BAND x d of a hole rim (part of M1).
HOLE_RIM_BAND = 2.0
# A bore is a hole of its part when its radius is at most this fraction of
# the part's extent around the bore axis (a tube's own bore is not).
HOLE_RADIUS_FRACTION = 0.5
FULLY_EXCLUDED = "fully excluded"

# Corner indices of the 4 faces of a tetra (CalculiX S1..S4, first 3 corners
# of core.extract.FACE_NODES).
_FACES = (("S1", (0, 1, 2)), ("S2", (0, 3, 1)), ("S3", (1, 3, 2)), ("S4", (2, 3, 0)))
_FACE_INDEX = {name: corners for name, corners in _FACES}
_EDGES = ((0, 1), (1, 2), (2, 0), (0, 3), (1, 3), (2, 3))
ZONE_TEXT = {"tie edge": "edge of a tie/contact interface",
             "hole rim": "rim of a tied hole bore (d = 2 x local element size)",
             "fixed": "fixed-support face", "load": "load face"}


# ----------------------------------------------------------------- settings
def _positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0 or number == float("inf"):
        return None
    return number


def measure_spec(study):
    """The study's stress measure: {"kind", "d", "p"} (d: "auto" or mm).

    optimization.stress_measure = {"kind": "peak_away_from_edges", "d":
    "auto" | <mm>} (also accepted: "d_mm": <mm>), {"kind": "percentile",
    "p": 99.5} or {"kind": "raw"}. Missing -> raw (studies before T-247
    are unchanged). An unknown kind raises ValueError."""
    raw = ((study or {}).get("optimization") or {}).get("stress_measure")
    if raw in (None, "", {}):
        return {"kind": KIND_RAW, "d": AUTO, "p": DEFAULT_P}
    if isinstance(raw, str):
        raw = {"kind": raw}
    if not isinstance(raw, dict):
        raise ValueError("optimization.stress_measure must be an object, got %r" % (raw,))
    kind = str(raw.get("kind") or KIND_RAW)
    aliases = {"m1": KIND_M1, "M1": KIND_M1, "m2": KIND_M2, "M2": KIND_M2,
               "peak": KIND_RAW, "raw_peak": KIND_RAW}
    kind = aliases.get(kind, kind)
    if kind not in KINDS:
        raise ValueError("optimization.stress_measure.kind %r is not one of %s"
                         % (kind, ", ".join(KINDS)))
    d = raw.get("d_mm", raw.get("d", AUTO))
    if d in (None, "", AUTO):
        d = AUTO
    else:
        value = _positive(d)
        if value is None:
            raise ValueError("optimization.stress_measure.d must be 'auto' or a "
                             "positive number of mm, got %r" % (d,))
        d = value
    p = raw.get("p", DEFAULT_P)
    p_value = _positive(p)
    if p_value is None or p_value > 100.0:
        raise ValueError("optimization.stress_measure.p must be in (0, 100], got %r" % (p,))
    return {"kind": kind, "d": d, "p": p_value}


def limit_spec(study, fallback_mpa=None):
    """The study's stress limit: {"kind": "per_part_fos", "fos": F} or
    {"kind": "single", "mpa": X}.

    optimization.stress_limit = {"kind": "per_part_fos", "fos": 2.0} or
    {"kind": "single", "mpa": X}; missing -> single with the legacy
    optimization.limits.max_stress_mpa (else `fallback_mpa`)."""
    optimization = (study or {}).get("optimization") or {}
    raw = optimization.get("stress_limit")
    legacy = _positive((optimization.get("limits") or {}).get("max_stress_mpa"))
    if raw in (None, "", {}):
        return {"kind": LIMIT_SINGLE, "mpa": legacy if legacy is not None else fallback_mpa}
    if not isinstance(raw, dict):
        raise ValueError("optimization.stress_limit must be an object, got %r" % (raw,))
    kind = str(raw.get("kind") or LIMIT_SINGLE)
    if kind not in LIMIT_KINDS:
        raise ValueError("optimization.stress_limit.kind %r is not one of %s"
                         % (kind, ", ".join(LIMIT_KINDS)))
    if kind == LIMIT_FOS:
        fos = _positive(raw.get("fos", DEFAULT_FOS))
        if fos is None:
            raise ValueError("optimization.stress_limit.fos must be a positive number, "
                             "got %r" % (raw.get("fos"),))
        return {"kind": LIMIT_FOS, "fos": fos}
    mpa = _positive(raw.get("mpa", raw.get("value", legacy)))
    return {"kind": LIMIT_SINGLE, "mpa": mpa if mpa is not None else fallback_mpa}


def is_default(study):
    """True for a study scored as before T-247 (raw peak, one MPa limit)."""
    return (measure_spec(study)["kind"] == KIND_RAW
            and limit_spec(study)["kind"] == LIMIT_SINGLE)


def scoring(study):
    """The scoring component of the result signature, or None for the
    default (raw + single limit: signatures of older studies are unchanged).
    It holds the measure (kind, d, p) and the limit KIND (not its value: a
    limit value is applied when rows are judged, never stored as a score)."""
    if is_default(study):
        return None
    measure = measure_spec(study)
    data = {"version": VERSION, "measure": measure["kind"],
            "limit": limit_spec(study)["kind"]}
    if measure["kind"] == KIND_M1:
        data["d"] = measure["d"]
    if measure["kind"] == KIND_M2:
        data["p"] = measure["p"]
    return data


def measure_text(spec):
    spec = spec or {}
    kind = spec.get("kind", KIND_RAW)
    if kind == KIND_M1:
        d = spec.get("d", AUTO)
        return "peak away from singular edges (M1, d %s)" % (
            "auto" if d == AUTO else "%g mm" % float(d))
    if kind == KIND_M2:
        return "%gth percentile (M2)" % float(spec.get("p", DEFAULT_P))
    return "raw peak"


def limit_text(spec):
    spec = spec or {}
    if spec.get("kind") == LIMIT_FOS:
        return "per part: yield / FOS %g" % float(spec.get("fos", DEFAULT_FOS))
    mpa = spec.get("mpa")
    return "single limit %s MPa" % ("%g" % float(mpa) if mpa else "not set")


# --------------------------------------------------------------- geometry
def _require_numpy():
    if np is None:
        raise RuntimeError("numpy is required for the smoothed stress measures")


def von_mises_array(components):
    """von Mises of an (n, >=6) array of sxx, syy, szz, sxy, syz, szx."""
    s = np.asarray(components, dtype=float)
    sxx, syy, szz, sxy, syz, szx = (s[:, i] for i in range(6))
    return np.sqrt(0.5 * ((sxx - syy) ** 2 + (syy - szz) ** 2 + (szz - sxx) ** 2)
                   + 3.0 * (sxy ** 2 + syz ** 2 + szx ** 2))


def _point_segment_min(points, a, b, chunk=2_000_000):
    """Min distance of each point (n,3) to the segments a-b (s,3)."""
    n, s = len(points), len(a)
    out = np.full(n, np.inf)
    if not n or not s:
        return out
    ab = b - a
    ab2 = np.einsum("ij,ij->i", ab, ab)
    ab2[ab2 == 0.0] = 1.0
    step = max(1, chunk // max(1, s))
    for start in range(0, n, step):
        p = points[start:start + step]
        ap = p[:, None, :] - a[None, :, :]
        t = np.clip(np.einsum("ijk,jk->ij", ap, ab) / ab2[None, :], 0.0, 1.0)
        diff = ap - t[:, :, None] * ab[None, :, :]
        out[start:start + step] = np.sqrt(np.min(np.einsum("ijk,ijk->ij", diff, diff),
                                                 axis=1))
    return out


def _point_triangle_min(points, tri, chunk=1_000_000):
    """Min distance of each point (n,3) to the triangles tri (t,3,3)."""
    n, t = len(points), len(tri)
    out = np.full(n, np.inf)
    if not n or not t:
        return out
    a, b, c = tri[:, 0], tri[:, 1], tri[:, 2]
    ab, ac = b - a, c - a
    normal = np.cross(ab, ac)
    nn = np.einsum("ij,ij->i", normal, normal)
    ok = nn > 0
    nn[~ok] = 1.0
    d00 = np.einsum("ij,ij->i", ab, ab)
    d01 = np.einsum("ij,ij->i", ab, ac)
    d11 = np.einsum("ij,ij->i", ac, ac)
    denom = d00 * d11 - d01 * d01
    denom[denom == 0.0] = 1.0
    step = max(1, chunk // max(1, t))
    for start in range(0, n, step):
        p = points[start:start + step]
        ap = p[:, None, :] - a[None, :, :]
        plane = np.einsum("ijk,jk->ij", ap, normal) / np.sqrt(nn)[None, :]
        d20 = np.einsum("ijk,jk->ij", ap, ab)
        d21 = np.einsum("ijk,jk->ij", ap, ac)
        v = (d11[None, :] * d20 - d01[None, :] * d21) / denom[None, :]
        w = (d00[None, :] * d21 - d01[None, :] * d20) / denom[None, :]
        inside = (v >= 0) & (w >= 0) & (v + w <= 1) & ok[None, :]
        best = np.where(inside, np.abs(plane), np.inf)
        result = np.min(best, axis=1)
        edges = np.minimum(np.minimum(
            _point_segment_min(p, a, b), _point_segment_min(p, b, c)),
            _point_segment_min(p, c, a))
        out[start:start + step] = np.minimum(result, edges)
    return out


def _point_point_min(points, targets, chunk=2_000_000):
    n, s = len(points), len(targets)
    out = np.full(n, np.inf)
    if not n or not s:
        return out
    step = max(1, chunk // max(1, s))
    for start in range(0, n, step):
        diff = points[start:start + step, None, :] - targets[None, :, :]
        out[start:start + step] = np.sqrt(np.min(np.einsum("ijk,ijk->ij", diff, diff),
                                                 axis=1))
    return out


def zone_distance(points, zone):
    """Distance of points (n,3) to a zone's geometry."""
    kind = zone.get("geometry")
    if kind == "segments":
        return _point_segment_min(points, zone["a"], zone["b"])
    if kind == "triangles":
        return _point_triangle_min(points, zone["tri"])
    return _point_point_min(points, zone["points"])


class _Mesh(object):
    """numpy view of a parse_deck() dict."""

    def __init__(self, deck):
        _require_numpy()
        ids = np.fromiter(deck["nodes"].keys(), dtype=np.int64,
                          count=len(deck["nodes"]))
        order = np.argsort(ids)
        self.ids = ids[order]
        xyz = np.array(list(deck["nodes"].values()), dtype=float).reshape(-1, 3)
        self.xyz = xyz[order]
        self.deck = deck

    def index(self, node_ids):
        node_ids = np.asarray(node_ids, dtype=np.int64)
        if not len(self.ids):
            return np.full(node_ids.shape, -1, np.int64)
        pos = np.clip(np.searchsorted(self.ids, node_ids), 0, len(self.ids) - 1)
        return np.where(self.ids[pos] == node_ids, pos, -1)


def _connectivity(mesh, element_ids):
    elements = mesh.deck["elements"]
    rows = [elements.get(eid) for eid in element_ids]
    rows = [(eid, row) for eid, row in zip(element_ids, rows) if row and len(row) >= 4]
    if not rows:
        return np.zeros(0, np.int64), np.zeros((0, 4), np.int64), np.zeros((0, 0), np.int64)
    width = max(len(row) for _eid, row in rows)
    full = np.full((len(rows), width), -1, np.int64)
    for index, (_eid, row) in enumerate(rows):
        full[index, :len(row)] = mesh.index(row)
    eids = np.array([eid for eid, _row in rows], np.int64)
    return eids, full[:, :4], full


def _face_keys(corners):
    """(m,3) node indices -> sorted int64 keys (one per face)."""
    s = np.sort(corners, axis=1)
    return s


def _key_view(sorted_rows):
    """Row-hashable view of an (m,k) int64 array."""
    rows = np.ascontiguousarray(sorted_rows)
    return rows.view(np.dtype((np.void, rows.dtype.itemsize * rows.shape[1]))).ravel()


class _Part(object):
    def __init__(self, name, mesh, element_ids):
        self.name = name
        self.eids, self.corners, self.full = _connectivity(mesh, element_ids)
        valid = self.full[self.full >= 0]
        self.nodes = np.unique(valid)
        xyz = mesh.xyz
        c = self.corners
        if len(c):
            p0, p1, p2, p3 = (xyz[c[:, i]] for i in range(4))
            self.volumes = np.abs(np.einsum("ij,ij->i", p1 - p0,
                                            np.cross(p2 - p0, p3 - p0))) / 6.0
            lengths = np.stack([np.linalg.norm(xyz[c[:, i]] - xyz[c[:, j]], axis=1)
                                for i, j in _EDGES], axis=1)
            self.mean_edge = lengths.mean(axis=1)
        else:
            self.volumes = np.zeros(0)
            self.mean_edge = np.zeros(0)
        faces = np.concatenate([c[:, list(corners)] for _name, corners in _FACES]) \
            if len(c) else np.zeros((0, 3), np.int64)
        keys = _face_keys(faces)
        view = _key_view(keys) if len(keys) else np.zeros(0)
        if len(keys):
            _uniq, inverse, counts = np.unique(view, return_inverse=True,
                                               return_counts=True)
            external = counts[inverse] == 1
        else:
            external = np.zeros(0, bool)
        self.ext_faces = faces[external]          # oriented corners
        self.ext_keys = keys[external]            # sorted corners
        # T-250: the corner opposite each external face (its element's 4th
        # corner), so the face's outward normal is known whatever the order.
        if len(c):
            opposite = np.concatenate([c[:, 6 - sum(corners)] for _name, corners
                                       in _FACES])
            self.ext_opposite = opposite[external]
        else:
            self.ext_opposite = np.zeros(0, np.int64)
        tri = xyz[self.ext_faces] if len(self.ext_faces) else np.zeros((0, 3, 3))
        if len(tri):
            area = 0.5 * np.linalg.norm(np.cross(tri[:, 1] - tri[:, 0],
                                                 tri[:, 2] - tri[:, 0]), axis=1)
        else:
            area = np.zeros(0)
        self.volume = float(self.volumes.sum())
        self.area = float(area.sum())
        self.thickness = 2.0 * self.volume / self.area if self.area > 0 else 0.0
        self.ext_nodes = np.unique(self.ext_faces) if len(self.ext_faces) else \
            np.zeros(0, np.int64)

    def outward(self, mesh, sorted_rows):
        """(unit outward normals, areas, centroids) of the part's external
        faces given as sorted corner rows (T-250)."""
        rows = np.asarray(sorted_rows, np.int64).reshape(-1, 3)
        if not len(rows) or not len(self.ext_keys):
            return np.zeros((0, 3)), np.zeros(0), np.zeros((0, 3))
        lookup = {key: i for i, key in enumerate(_key_view(self.ext_keys).tolist())}
        index = np.array([lookup.get(key, -1) for key in _key_view(rows).tolist()],
                         np.int64)
        index = index[index >= 0]
        tri = mesh.xyz[self.ext_faces[index]]
        normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        length = np.linalg.norm(normal, axis=1)
        length[length == 0.0] = 1.0
        normal = normal / length[:, None]
        towards_opposite = np.einsum("ij,ij->i", normal,
                                     mesh.xyz[self.ext_opposite[index]] - tri[:, 0])
        normal[towards_opposite > 0] *= -1.0
        return normal, 0.5 * length, tri.mean(axis=1)

    def local_edge(self, zone_nodes):
        """Mean edge length of the part's elements touching zone_nodes."""
        if not len(self.corners):
            return 0.0
        touch = np.isin(self.corners, zone_nodes).any(axis=1)
        if not touch.any():
            return float(self.mean_edge.mean())
        return float(self.mean_edge[touch].mean())


def _surface_faces(mesh, deck, name, part_of_element):
    """{part: (m,3) corner indices} of an element-type *SURFACE."""
    out = {}
    for eid, face in deck["surfaces"].get(name) or []:
        element = deck["elements"].get(eid)
        part = part_of_element.get(eid)
        corners = _FACE_INDEX.get(str(face).upper())
        if element is None or part is None or corners is None or len(element) < 4:
            continue
        out.setdefault(part, []).append([element[i] for i in corners])
    return {part: mesh.index(np.array(rows, np.int64)) for part, rows in out.items()}


def _surface_nodes(deck, name):
    """Node ids of a node-type *SURFACE (its node sets or node ids)."""
    nodes = set()
    for item in deck.get("node_surfaces", {}).get(name) or []:
        if isinstance(item, int):
            nodes.add(item)
        else:
            nodes.update(deck["nsets"].get(item) or [])
    return nodes


def _centroid_match(mesh, candidates, other_tri, tol):
    """Rows of candidates (m,3 node indices) whose centroid lies within tol
    of the triangles other_tri (t,3,3)."""
    if not len(candidates) or not len(other_tri):
        return np.zeros(len(candidates), bool)
    centroids = mesh.xyz[candidates].mean(axis=1)
    lo = other_tri.reshape(-1, 3).min(axis=0) - tol
    hi = other_tri.reshape(-1, 3).max(axis=0) + tol
    near = np.all((centroids >= lo) & (centroids <= hi), axis=1)
    out = np.zeros(len(candidates), bool)
    if near.any():
        dist = _point_triangle_min(centroids[near], other_tri)
        out[np.nonzero(near)[0]] = dist <= tol
    return out


def interface_faces(mesh, parts, deck, with_ties=False):
    """{part: (m,3) sorted corner indices of the part's tie/contact faces}
    and the list of interfaces [{name, kind, slave, master, parts, tol}].
    with_ties (T-250): also {part: {interface index: (m,3) faces}}."""
    part_of_element = {}
    for name, part in parts.items():
        for eid in part.eids.tolist():
            part_of_element[eid] = name
    node_part = {}
    for name, part in parts.items():
        for node in part.nodes.tolist():
            node_part[node] = name
    pairs = []
    for tie in deck.get("ties") or []:
        pairs.append(dict(tie, kind="tie"))
    for slave, master in deck.get("contact_pairs") or []:
        pairs.append({"name": "%s/%s" % (slave, master), "slave": slave,
                      "master": master, "tolerance": None, "kind": "contact"})
    faces = {}
    interfaces = []
    by_tie = {}
    current = {"index": None}

    def add(part, rows):
        if len(rows):
            rows = np.sort(rows, axis=1)
            faces.setdefault(part, []).append(rows)
            by_tie.setdefault(part, {}).setdefault(current["index"], []).append(rows)

    for pair_index, pair in enumerate(pairs):
        current["index"] = pair_index
        sides = {}
        for role in ("slave", "master"):
            name = pair.get(role)
            if name in deck["surfaces"] and deck["surfaces"][name]:
                sides[role] = ("element", _surface_faces(mesh, deck, name, part_of_element))
            else:
                sides[role] = ("node", _surface_nodes(deck, name))
        tol = pair.get("tolerance")
        tol = 0.5 * float(tol) if tol else None
        involved = set()
        element_tri = []
        for role in ("slave", "master"):
            kind, data = sides[role]
            if kind == "element":
                for part, rows in data.items():
                    add(part, rows)
                    involved.add(part)
                    element_tri.append(mesh.xyz[rows])
        tri = np.concatenate(element_tri) if element_tri else np.zeros((0, 3, 3))
        for role in ("slave", "master"):
            kind, data = sides[role]
            if kind != "node" or not data:
                continue
            idx = mesh.index(np.array(sorted(data), np.int64))
            idx = idx[idx >= 0]
            by_part = {}
            for node in idx.tolist():
                owner = node_part.get(node)
                if owner is not None:
                    by_part.setdefault(owner, []).append(node)
            for owner, nodes in by_part.items():
                part = parts[owner]
                involved.add(owner)
                if len(tri):
                    # Every external face of the slave part that lies on the
                    # other side's faces (centroid within the tie tolerance),
                    # also where the tie planner dropped a node (a node that
                    # is dependent in another tie): no holes in the region.
                    local_tol = tol if tol else 0.5 * float(part.mean_edge.mean() or 1.0)
                    keep = _centroid_match(mesh, part.ext_faces, tri, local_tol)
                    add(owner, part.ext_faces[keep])
                else:
                    hit = np.isin(part.ext_faces, np.array(nodes, np.int64))
                    add(owner, part.ext_faces[hit.all(axis=1)])
        interfaces.append({"name": pair.get("name"), "kind": pair["kind"],
                           "slave": pair.get("slave"), "master": pair.get("master"),
                           "parts": sorted(involved),
                           "tolerance_mm": tol})
    merged = {}
    for part, chunks in faces.items():
        rows = np.concatenate(chunks)
        view = _key_view(rows)
        _u, first = np.unique(view, return_index=True)
        merged[part] = rows[np.sort(first)]
    # T-250: each part's faces per interface (index into `interfaces`).
    for part, ties in by_tie.items():
        for index in list(ties):
            ties[index] = np.concatenate(ties[index])
    if with_ties:
        return merged, interfaces, by_tie
    return merged, interfaces


def _components(edges):
    """Connected groups (lists of edge rows) of an (e,2) edge array."""
    parent = {}

    def find(x):
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    for a, b in edges.tolist():
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    groups = {}
    for index, (a, _b) in enumerate(edges.tolist()):
        groups.setdefault(find(a), []).append(index)
    return list(groups.values())


def _is_hole(seg, ext_sorted):
    """True when a small closed edge loop is covered by external faces built
    from its own nodes only (the faces fill it)."""
    nodes = np.unique(seg)
    if not len(ext_sorted):
        return False
    inside = ext_sorted[np.isin(ext_sorted, nodes).all(axis=1)]
    if not len(inside):
        return False
    covered = set()
    for row in inside.tolist():
        for a, b in ((row[0], row[1]), (row[1], row[2]), (row[0], row[2])):
            covered.add((min(a, b), max(a, b)))
    return all((min(a, b), max(a, b)) in covered for a, b in seg.tolist())


def _smooth_patches(rows, normals, cos_limit):
    """Patch label per face: faces sharing an edge whose normals differ by
    less than the crease angle are joined (union-find)."""
    n = len(rows)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owners = {}
    for index, row in enumerate(rows.tolist()):
        for a, b in ((row[0], row[1]), (row[1], row[2]), (row[0], row[2])):
            owners.setdefault((min(a, b), max(a, b)), []).append(index)
    for faces in owners.values():
        if len(faces) != 2:
            continue
        i, j = faces
        if float(np.dot(normals[i], normals[j])) >= cos_limit:
            ri, rj = find(i), find(j)
            if ri != rj:
                parent[ri] = rj
    return np.array([find(i) for i in range(n)], np.int64), owners


def bore_patch(normals, areas, centroids, part_points=None):
    """T-250 (G-140): is a patch of a part's interface faces a HOLE BORE: a
    cylindrical surface lying inside the part (concave: the part's outward
    normals point at the cylinder axis) that is a hole of the part (its
    radius at most HOLE_RADIUS_FRACTION of the part's extent around the
    axis, so a tube's own bore, or a plate face wrapped round a tube, is not
    a hole)? Returns {bore, radius_mm, axis, concave, spread, extent_mm}
    (bore False for planes, convex cylinders such as a sleeve's outer face,
    and irregular patches)."""
    out = {"bore": False, "radius_mm": None, "axis": None, "concave": None,
           "spread": None, "extent_mm": None}
    if len(normals) < 3 or float(areas.sum()) <= 0:
        return out
    w = areas / areas.sum()
    scatter = np.einsum("i,ij,ik->jk", w, normals, normals)
    values, vectors = np.linalg.eigh(scatter)
    out["spread"] = [round(float(v), 4) for v in values]
    # A cylinder: every normal is perpendicular to the axis (smallest
    # eigenvalue ~0) and they fan out around it (middle one clearly > 0).
    if values[0] > BORE_AXIS_TOL or values[1] < BORE_FAN_MIN:
        return out
    axis = vectors[:, 0]
    n_perp = normals - np.outer(normals @ axis, axis)
    n_len = np.linalg.norm(n_perp, axis=1)
    n_len[n_len == 0] = 1.0
    n_perp = n_perp / n_len[:, None]
    # The point nearest to every normal line (in the plane across the axis).
    eye = np.eye(3) - np.outer(axis, axis)
    matrix = np.zeros((3, 3))
    rhs = np.zeros(3)
    for weight, normal, centroid in zip(w, n_perp, centroids):
        proj = eye - np.outer(normal, normal)
        matrix += weight * proj
        rhs += weight * proj @ centroid
    matrix += np.outer(axis, axis)  # pin the free axial coordinate
    rhs += axis * float(axis @ (w @ centroids))
    try:
        centre = np.linalg.solve(matrix, rhs)
    except np.linalg.LinAlgError:
        return out
    to_axis = (centre[None, :] - centroids) @ eye
    signed = np.einsum("ij,ij->i", n_perp, to_axis)
    radius = np.abs(signed)
    mean_r = float(w @ radius)
    if mean_r <= 0:
        return out
    concave = float(w @ np.sign(signed))
    scatter_r = float(np.sqrt(w @ (radius - mean_r) ** 2)) / mean_r
    out.update({"radius_mm": round(mean_r, 4), "axis": [round(float(v), 6) for v in axis],
                "concave": round(concave, 4), "radius_scatter": round(scatter_r, 4)})
    cylinder = bool(concave >= BORE_CONCAVE_MIN and scatter_r <= BORE_RADIUS_TOL)
    hole = True
    if cylinder and part_points is not None and len(part_points):
        # The part's extent around the axis, over the slab the bore spans
        # along its axis (a bend elsewhere in the part does not count).
        pts = np.asarray(part_points, float) - centre[None, :]
        along = pts @ axis
        span = centroids @ axis - float(centre @ axis)
        slab = (along >= span.min() - 1e-6) & (along <= span.max() + 1e-6)
        rel = (pts[slab] if slab.any() else pts) @ eye
        extent = float(np.sqrt(np.max(np.einsum("ij,ij->i", rel, rel))))
        out["extent_mm"] = round(extent, 4)
        hole = mean_r <= HOLE_RADIUS_FRACTION * extent
    out["cylinder"] = cylinder
    out["bore"] = bool(cylinder and hole)
    return out


def bore_ties(mesh, part, by_tie):
    """T-250 (G-140): {interface index: bore info} of the interfaces that
    are hole bores of this part: the part's faces of that interface include
    a hole-bore patch (bore_patch()); e.g. a plate's sleeve recess (its bore
    wall plus the seat) or a bamboo/plug bolt bore."""
    out = {}
    points = mesh.xyz[part.nodes] if len(part.nodes) else None
    for index, rows in (by_tie or {}).items():
        rows = np.asarray(rows, np.int64).reshape(-1, 3)
        if not len(rows):
            continue
        normals, areas, centroids = part.outward(mesh, rows)
        if len(normals) != len(rows):
            continue
        labels, _owners = _smooth_patches(rows, normals, BORE_CREASE_COS)
        for label in np.unique(labels).tolist():
            pick = labels == label
            info = bore_patch(normals[pick], areas[pick], centroids[pick], points)
            if info["bore"]:
                out[index] = dict(info, keys=set(_key_view(rows).tolist()))
                break
    return out


def tie_edge_zones(mesh, part, faces, bores=None):
    """Zones (one per connected edge loop) of a part's interface boundary:
    edges of its interface faces used once among them (the other face at the
    edge is a free surface, or the fixed or load face).

    T-250 (G-140): a loop whose interface faces all belong to interfaces
    that are hole bores of this part (`bores`, bore_ties(): a cylindrical
    tie surface lying inside the part, e.g. the sleeve recess of a plate or
    a bolt bore of the bamboo or a plug) is a 'hole rim' zone; its d is
    2 x the local element size with no wall-thickness floor."""
    if faces is None or not len(faces):
        return []
    # Only faces that are external faces of this part count.
    ext = set(_key_view(np.sort(part.ext_faces, axis=1)).tolist()) if len(part.ext_faces) \
        else set()
    rows = np.array([row for row, key in zip(faces, _key_view(faces).tolist())
                     if key in ext], np.int64).reshape(-1, 3)
    if not len(rows):
        return []
    edges = np.concatenate([rows[:, [0, 1]], rows[:, [1, 2]], rows[:, [2, 0]]])
    edges = np.sort(edges, axis=1)
    view = _key_view(edges)
    _u, inverse, counts = np.unique(view, return_inverse=True, return_counts=True)
    boundary = edges[counts[inverse] == 1]
    if not len(boundary):
        return []
    zones = []
    ext_sorted = np.sort(part.ext_faces, axis=1) if len(part.ext_faces) else \
        np.zeros((0, 3), np.int64)
    owners = {}
    row_keys = _key_view(rows).tolist()
    for index, row in enumerate(rows.tolist()):
        for a, b in ((row[0], row[1]), (row[1], row[2]), (row[0], row[2])):
            owners.setdefault((min(a, b), max(a, b)), []).append(index)
    bore_of_key = {}
    for info in (bores or {}).values():
        for key in info["keys"]:
            bore_of_key.setdefault(key, info)
    for group in _components(boundary):
        seg = boundary[group]
        if len(seg) <= HOLE_EDGES and _is_hole(seg, ext_sorted):
            # One or two faces inside an interface that no tie surface
            # covers (a face between the faces of two ties): a hole, not
            # an edge where the interface ends.
            continue
        kind, bore = "tie edge", None
        if bore_of_key:
            adjacent = [row_keys[face] for a, b in seg.tolist()
                        for face in owners.get((min(a, b), max(a, b)), [])]
            if adjacent and all(key in bore_of_key for key in adjacent):
                kind = HOLE_RIM
                bore = bore_of_key[adjacent[0]]
        zone = {"kind": kind, "geometry": "segments",
                "a": mesh.xyz[seg[:, 0]], "b": mesh.xyz[seg[:, 1]],
                "nodes": np.unique(seg), "edges": len(seg)}
        if bore is not None:
            zone["bore_radius_mm"] = bore.get("radius_mm")
        zones.append(zone)
    return zones


def face_zone(mesh, part, node_ids, kind):
    """The part's external faces whose 3 corners are in node_ids (or the
    points themselves when they form no face)."""
    if not node_ids:
        return None
    idx = mesh.index(np.array(sorted(node_ids), np.int64))
    idx = idx[idx >= 0]
    mine = idx[np.isin(idx, part.nodes)]
    if not len(mine):
        return None
    if len(part.ext_faces):
        hit = np.isin(part.ext_faces, mine).all(axis=1)
        faces = part.ext_faces[hit]
    else:
        faces = np.zeros((0, 3), np.int64)
    if len(faces):
        return {"kind": kind, "geometry": "triangles", "tri": mesh.xyz[faces],
                "nodes": np.unique(faces), "faces": len(faces)}
    return {"kind": kind, "geometry": "points", "points": mesh.xyz[mine],
            "nodes": mine, "faces": 0}


def _nodal_vm(mesh, stress):
    vm = np.full(len(mesh.ids), np.nan)
    if not stress:
        return vm
    ids = np.fromiter(stress.keys(), dtype=np.int64, count=len(stress))
    comps = np.array([list(v[:6]) + [0.0] * (6 - len(v[:6])) for v in stress.values()],
                     dtype=float).reshape(-1, 6)
    pos = mesh.index(ids)
    ok = pos >= 0
    vm[pos[ok]] = von_mises_array(comps[ok])
    return vm


def weighted_percentile(values, weights, p):
    """The p-th percentile of values with weights (linear in the cumulative
    weight, midpoint rule: a value's weight is centred on it)."""
    values = np.asarray(values, float)
    weights = np.asarray(weights, float)
    ok = np.isfinite(values) & (weights > 0)
    values, weights = values[ok], weights[ok]
    if not len(values):
        return None
    if len(values) == 1:
        return float(values[0])
    order = np.argsort(values)
    v, w = values[order], weights[order]
    cum = np.cumsum(w) - 0.5 * w
    target = float(p) / 100.0 * w.sum()
    return float(np.interp(target, cum, v))


def _node_weights(mesh, part):
    weights = np.zeros(len(mesh.ids))
    if not len(part.full):
        return weights
    full = part.full
    counts = (full >= 0).sum(axis=1)
    share = part.volumes / np.maximum(counts, 1)
    for column in range(full.shape[1]):
        col = full[:, column]
        ok = col >= 0
        np.add.at(weights, col[ok], share[ok])
    return weights


def _location(mesh, part, node, zones, distances=None):
    xyz = mesh.xyz[node]
    info = {"node": int(mesh.ids[node]), "xyz": [round(float(v), 6) for v in xyz],
            "surface": bool(np.isin(node, part.ext_nodes))}
    best = None
    for zone in zones:
        dist = float(zone_distance(xyz[None, :], zone)[0])
        if best is None or dist < best[0]:
            best = (dist, zone)
    if best is not None:
        info["nearest_zone"] = best[1]["kind"]
        info["zone_distance_mm"] = round(best[0], 6)
        info["in_zone"] = bool(best[0] <= best[1]["d_mm"])
    return info


def _zone_centroid(zone):
    if zone["geometry"] == "segments":
        return 0.5 * (zone["a"].mean(axis=0) + zone["b"].mean(axis=0))
    if zone["geometry"] == "triangles":
        return zone["tri"].reshape(-1, 3).mean(axis=0)
    return zone["points"].mean(axis=0)


def _reference_d(d_ref, part, kind, centroid):
    """The d of the reference result's zone of the same part and kind whose
    centroid is nearest (None without a reference)."""
    if not d_ref:
        return None
    rows = (((d_ref.get("parts") or {}).get(part) or {}).get("zones")) or []
    best = None
    for row in rows:
        if row.get("kind") != kind or row.get("d_mm") is None or not row.get("centroid"):
            continue
        gap = float(np.linalg.norm(np.asarray(row["centroid"], float) - centroid))
        if best is None or gap < best[0]:
            best = (gap, float(row["d_mm"]))
    if best is None and kind == HOLE_RIM:
        # T-250: a reference computed before hole rims existed (check
        # version 1) has the same edge as a 'tie edge'; its d on the
        # reference mesh under the hole-rim rule is 2 x its local edge.
        for row in rows:
            if (row.get("kind") != "tie edge" or not row.get("local_edge_mm")
                    or not row.get("centroid")):
                continue
            gap = float(np.linalg.norm(np.asarray(row["centroid"], float) - centroid))
            if best is None or gap < best[0]:
                best = (gap, D_FACTOR * float(row["local_edge_mm"]))
    return None if best is None else best[1]


def _hole_rim_value(mesh, part, rims, values, kept, xyz):
    """T-250 (G-140): the part's hole-rim value: the peak nodal von Mises of
    its kept nodes (outside d) within HOLE_RIM_BAND x d of a hole rim. It is
    part of M1 (the rims beyond d are judged)."""
    best = None
    for zone in rims:
        d_mm = float(zone["d_mm"])
        band = HOLE_RIM_BAND * d_mm
        geometry = np.concatenate([zone["a"], zone["b"]])
        lo, hi = geometry.min(axis=0) - band, geometry.max(axis=0) + band
        near = np.all((xyz >= lo) & (xyz <= hi), axis=1) & kept
        if not near.any():
            continue
        idx = np.nonzero(near)[0]
        dist = zone_distance(xyz[idx], zone)
        idx = idx[dist <= band]
        if not len(idx):
            continue
        local = idx[int(np.argmax(values[idx]))]
        if best is None or values[local] > best[0]:
            best = (float(values[local]), local, d_mm)
    out = {"hole_rims": len(rims),
           "hole_rim_d_mm": round(min(float(z["d_mm"]) for z in rims), 6)}
    if best is not None:
        out["hole_rim_mpa"] = best[0]
        out["hole_rim_location"] = _location(mesh, part, part.nodes[best[1]], rims)
    else:
        out["hole_rim_mpa"] = None
    return out


def compute(deck, stress, d=AUTO, p=DEFAULT_P, keep_zones=False, d_ref=None):
    """Per-part raw, M1 and M2 (see the module docstring).

    deck: core.extract.parse_deck(); stress: {node: components}. d: "auto"
    or mm. d_ref: a reference result (compact() of the same design on the
    mesh the limit was judged on, e.g. the coarsest convergence level or the
    DOE row of a verified design): with d "auto", each zone takes the d of
    the reference zone of the same part and kind nearest to it, so the
    excluded zone stays the same size in mm when the mesh is refined (auto d
    alone shrinks with the element size and would move M1 towards the
    singular edge by construction). Returns {"version", "d", "p", "parts":
    {part: {...}}, "warnings": [...], "interfaces": n} (with "zones"
    geometry when keep_zones)."""
    _require_numpy()
    mesh = _Mesh(deck)
    vm = _nodal_vm(mesh, stress)
    names = [name for name in deck["sections"] if name and name.upper() != "EALL"]
    parts = {}
    for name in sorted(names):
        part = _Part(name, mesh, deck["elsets"].get(name) or [])
        if len(part.nodes):
            parts[name] = part
    faces, interfaces, by_tie = interface_faces(mesh, parts, deck, with_ties=True)
    boundary = set(deck.get("boundary") or ())
    cload = set(deck.get("cload") or ())
    out = {"version": CHECK_VERSION, "d": d, "p": float(p), "parts": {}, "warnings": [],
           "d_reference": bool(d_ref),
           "interfaces": len(interfaces),
           "method": "M1: max nodal von Mises farther than d from the part's tie/contact "
                     "boundary edges, fixed face and load face; d = max(2 x local mean "
                     "element edge, part thickness 2V/S) unless set; hole rims (tie "
                     "edges of a hole bore): d = 2 x local mean element edge; M2: %g-th "
                     "volume-weighted percentile" % float(p)}
    if keep_zones:
        out["zones"] = {}
        surface_faces, excluded_all = [], np.zeros(len(mesh.ids), bool)
    for name, part in parts.items():
        bores = bore_ties(mesh, part, by_tie.get(name))
        zones = tie_edge_zones(mesh, part, faces.get(name), bores)
        for node_ids, kind in ((boundary, "fixed"), (cload, "load")):
            zone = face_zone(mesh, part, node_ids, kind)
            if zone is not None:
                zones.append(zone)
        excluded = np.zeros(len(part.nodes), bool)
        xyz = mesh.xyz[part.nodes]
        zone_rows = []
        for zone in zones:
            local = part.local_edge(zone["nodes"])
            centroid = _zone_centroid(zone)
            source = "auto"
            if d != AUTO:
                d_mm, source = float(d), "set"
            else:
                # T-250 (G-140): a hole rim has no wall-thickness floor.
                d_mm = (D_FACTOR * local if zone["kind"] == HOLE_RIM
                        else max(D_FACTOR * local, part.thickness))
                frozen = _reference_d(d_ref, name, zone["kind"], centroid)
                if frozen is not None:
                    d_mm, source = frozen, "reference"
            zone["d_mm"] = d_mm
            zone["local_edge_mm"] = local
            geometry = zone.get("a") if zone["geometry"] == "segments" else (
                zone["tri"].reshape(-1, 3) if zone["geometry"] == "triangles"
                else zone["points"])
            lo = np.min(geometry, axis=0) - d_mm
            hi = np.max(geometry, axis=0) + d_mm
            if zone["geometry"] == "segments":
                lo = np.minimum(lo, np.min(zone["b"], axis=0) - d_mm)
                hi = np.maximum(hi, np.max(zone["b"], axis=0) + d_mm)
            near = np.all((xyz >= lo) & (xyz <= hi), axis=1) & ~excluded
            count = 0
            if near.any():
                dist = zone_distance(xyz[near], zone)
                inside = dist <= d_mm
                idx = np.nonzero(near)[0][inside]
                excluded[idx] = True
                count = int(len(idx))
            if zone["kind"] == HOLE_RIM and zone.get("bore_radius_mm"):
                extra = {"bore_radius_mm": zone["bore_radius_mm"]}
            else:
                extra = {}
            zone_rows.append(dict({"kind": zone["kind"], "d_mm": round(d_mm, 6),
                              "d_source": source,
                              "centroid": [round(float(v), 4) for v in centroid],
                              "local_edge_mm": round(local, 6),
                              "size": int(zone.get("edges") or zone.get("faces") or
                                          len(zone["nodes"])),
                              "excluded_nodes": count}, **extra))
        values = vm[part.nodes]
        have = np.isfinite(values)
        row = {"material": deck["sections"].get(name), "nodes": int(len(part.nodes)),
               "thickness_mm": round(part.thickness, 6),
               "mean_edge_mm": round(float(part.mean_edge.mean()) if len(part.mean_edge)
                                     else 0.0, 6),
               "zones": zone_rows,
               "excluded_fraction": round(float(excluded.mean()) if len(excluded) else 0.0, 6),
               "d_mm": round(max([z["d_mm"] for z in zone_rows]), 6) if zone_rows else None,
               "d_min_mm": round(min([z["d_mm"] for z in zone_rows]), 6) if zone_rows else None}
        if not have.any():
            row.update(raw_mpa=None, m1_mpa=None, m2_mpa=None,
                       note="no nodal stress for this part")
            out["parts"][name] = row
            continue
        raw_i = int(np.nanargmax(np.where(have, values, -np.inf)))
        row["raw_mpa"] = float(values[raw_i])
        row["raw_location"] = _location(mesh, part, part.nodes[raw_i], zones)
        kept = have & ~excluded
        if kept.any():
            m1_i = int(np.argmax(np.where(kept, values, -np.inf)))
            row["m1_mpa"] = float(values[m1_i])
            row["m1_location"] = _location(mesh, part, part.nodes[m1_i], zones)
        else:
            row["m1_mpa"] = None
            row["m1_status"] = FULLY_EXCLUDED
        rims = [zone for zone in zones if zone["kind"] == HOLE_RIM]
        if rims:
            row.update(_hole_rim_value(mesh, part, rims, values, kept, xyz))
        weights = _node_weights(mesh, part)[part.nodes]
        row["m2_mpa"] = weighted_percentile(values, weights, p)
        if row["excluded_fraction"] > WARN_EXCLUDED:
            text = ("%s: the singular zones exclude %.0f%% of the part's nodes (d %s mm)"
                    % (name, 100.0 * row["excluded_fraction"],
                       "%.3g" % row["d_mm"] if row["d_mm"] is not None else "-"))
            if row["m1_mpa"] is None:
                text += "; no node is left: M1 is not defined, M2 stands in for the limit"
            row["warning"] = text
            out["warnings"].append(text)
        out["parts"][name] = row
        if keep_zones:
            out["zones"][name] = {"zones": zones, "excluded_nodes": part.nodes[excluded],
                                  "excluded_ids": mesh.ids[part.nodes[excluded]]}
            surface_faces.append(part.ext_faces)
            excluded_all[part.nodes[excluded]] = True
    if keep_zones:
        faces = np.concatenate(surface_faces) if surface_faces else np.zeros((0, 3), np.int64)
        used = np.unique(faces) if len(faces) else np.zeros(0, np.int64)
        remap = np.full(len(mesh.ids), -1, np.int64)
        remap[used] = np.arange(len(used))
        out["surface"] = {"points": mesh.xyz[used], "triangles": remap[faces],
                          "excluded": excluded_all[used].astype(int),
                          "von_mises": np.nan_to_num(vm[used])}
    return out


def write_zone_vtu(path, check):
    """ASCII VTU of compute(..., keep_zones=True)["surface"]: the external
    surface of every part with point data 'singular_zone' (1 = excluded
    from M1) and 'von_mises_stress' (MPa). For the report figure."""
    surface = check["surface"]
    points, tris = surface["points"], surface["triangles"]
    lines = ['<?xml version="1.0"?>',
             '<VTKFile type="UnstructuredGrid" version="0.1" byte_order="LittleEndian">',
             "<UnstructuredGrid>",
             '<Piece NumberOfPoints="%d" NumberOfCells="%d">' % (len(points), len(tris)),
             "<PointData Scalars=\"singular_zone\">",
             '<DataArray type="Int32" Name="singular_zone" format="ascii">',
             " ".join(str(int(v)) for v in surface["excluded"]), "</DataArray>",
             '<DataArray type="Float64" Name="von_mises_stress" format="ascii">',
             " ".join("%.6g" % v for v in surface["von_mises"]), "</DataArray>",
             "</PointData>", "<Points>",
             '<DataArray type="Float64" NumberOfComponents="3" format="ascii">',
             " ".join("%.6g %.6g %.6g" % tuple(row) for row in points), "</DataArray>",
             "</Points>", "<Cells>",
             '<DataArray type="Int64" Name="connectivity" format="ascii">',
             " ".join("%d %d %d" % tuple(row) for row in tris), "</DataArray>",
             '<DataArray type="Int64" Name="offsets" format="ascii">',
             " ".join(str(3 * (i + 1)) for i in range(len(tris))), "</DataArray>",
             '<DataArray type="UInt8" Name="types" format="ascii">',
             " ".join("5" for _i in range(len(tris))), "</DataArray>",
             "</Cells>", "</Piece>", "</UnstructuredGrid>", "</VTKFile>"]
    from pathlib import Path
    Path(path).write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    return path


def compute_files(inp_path, frd_path, d=AUTO, p=DEFAULT_P, keep_zones=False,
                  d_ref=None):
    """compute() from a run's job.inp and job.frd (None when one is missing)."""
    from pathlib import Path
    from OptiFEM.core import extract
    inp_path, frd_path = Path(inp_path), Path(frd_path)
    if not inp_path.is_file() or not frd_path.is_file():
        return None
    deck = extract.parse_deck(inp_path.read_text(encoding="utf-8", errors="replace"))
    stress = extract.frd_stress(frd_path)
    return compute(deck, stress, d=d, p=p, keep_zones=keep_zones, d_ref=d_ref)


# ------------------------------------------------------------ evaluation
def value_of(row, kind):
    """(value MPa, measure used) of one part row for the measure kind; a fully
    excluded part falls back to M2 (named)."""
    if kind == KIND_RAW:
        return row.get("raw_mpa"), KIND_RAW
    if kind == KIND_M2:
        return row.get("m2_mpa"), KIND_M2
    if row.get("m1_mpa") is not None:
        return row.get("m1_mpa"), KIND_M1
    if row.get("m2_mpa") is not None:
        return row.get("m2_mpa"), KIND_M2
    return None, None


def part_limits(limit, yields, parts):
    """{part: (limit MPa or None, yield MPa or None, reason)}."""
    out = {}
    by_part = {}
    for item in (yields or {}).get("parts") or []:
        by_part[item.get("part")] = item
    for part in parts:
        info = by_part.get(part) or {}
        y = info.get("yield_mpa")
        if limit.get("kind") == LIMIT_FOS:
            if y:
                out[part] = (float(y) / float(limit["fos"]), float(y), None)
            else:
                out[part] = (None, None, info.get("reason") or
                             "no yield in materials table")
        else:
            out[part] = (limit.get("mpa"), float(y) if y else None, None)
    return out


def evaluate(check, measure, limit, yields=None):
    """Judge one result's per-part stresses against the limit.

    check: compute() output (or the compact stored form); measure:
    measure_spec(); limit: limit_spec(); yields: core.materials.part_yields()
    (needed for per_part_fos). Returns {"parts": {part: {value_mpa, measure,
    limit_mpa, yield_mpa, fos, margin, note}}, "governing": {part, value_mpa,
    limit_mpa, utilisation, margin} or None, "utilisation": max value/limit,
    "feasible": bool or None, "skipped": [part ...]}."""
    parts = (check or {}).get("parts") or {}
    limits = part_limits(limit, yields, list(parts))
    out = {"parts": {}, "governing": None, "utilisation": None, "feasible": None,
           "skipped": [], "measure": measure.get("kind"), "limit": dict(limit)}
    worst = None
    for part in sorted(parts):
        row = parts[part]
        value, used = value_of(row, measure.get("kind"))
        lim, y, reason = limits.get(part, (None, None, None))
        item = {"value_mpa": value, "measure": used, "limit_mpa": lim, "yield_mpa": y,
                "fos": (y / value) if (y and value) else None, "margin": None}
        if used and used != measure.get("kind"):
            item["note"] = "%s: M1 not defined (part fully excluded); M2 used" % part
        if value is None or lim is None:
            item["note"] = item.get("note") or reason or "not checked"
            out["skipped"].append(part)
        else:
            item["margin"] = (lim - value) / lim
            ratio = value / lim
            if worst is None or ratio > worst[0]:
                worst = (ratio, part, value, lim)
        out["parts"][part] = item
    if worst is not None:
        out["governing"] = {"part": worst[1], "value_mpa": worst[2], "limit_mpa": worst[3],
                            "utilisation": worst[0], "margin": 1.0 - worst[0]}
        out["utilisation"] = worst[0]
        out["feasible"] = worst[0] <= 1.0
    return out


def compact(check, measure=None):
    """The stored (result.json) form of compute(): per part the numbers and
    locations, no geometry."""
    if not check:
        return None
    keep = ("material", "nodes", "thickness_mm", "mean_edge_mm", "excluded_fraction",
            "d_mm", "d_min_mm", "raw_mpa", "raw_location", "m1_mpa", "m1_location",
            "m1_status", "m2_mpa", "warning", "note", "zones", "hole_rims",
            "hole_rim_d_mm", "hole_rim_mpa", "hole_rim_location")
    parts = {}
    for name, row in (check.get("parts") or {}).items():
        parts[name] = {key: row[key] for key in keep if key in row}
    out = {"version": check.get("version", CHECK_VERSION), "d": check.get("d"),
           "d_reference": bool(check.get("d_reference")),
           "p": check.get("p"), "method": check.get("method"), "parts": parts,
           "warnings": list(check.get("warnings") or []),
           "interfaces": check.get("interfaces")}
    if measure:
        out["measure"] = dict(measure)
    return out


__all__ = ["KIND_RAW", "KIND_M1", "KIND_M2", "KINDS", "KIND_TITLES", "LIMIT_FOS",
           "LIMIT_SINGLE", "measure_spec", "limit_spec", "is_default", "scoring",
           "measure_text", "limit_text", "compute", "compute_files", "evaluate",
           "compact", "weighted_percentile", "value_of", "part_limits",
           "zone_distance", "tie_edge_zones", "interface_faces", "face_zone",
           "write_zone_vtu", "KIND_SHORT", "FULLY_EXCLUDED", "HOLE_RIM",
           "CHECK_VERSION", "bore_patch", "bore_ties", "is_current"]


def is_current(check):
    """True when a stored stress check was computed with the current rule
    (CHECK_VERSION; T-250 hole rims)."""
    try:
        return int((check or {}).get("version") or 0) >= CHECK_VERSION
    except (TypeError, ValueError):
        return False
