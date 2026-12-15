"""FRD/DAT parsing and result extraction.

Pure Python. The parser accepts the whitespace-delimited FRD blocks written by
CalculiX and is intentionally tolerant of banner/header lines.
"""

import re
from pathlib import Path

NUMBER_RE = re.compile(r"[-+]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[Ee][-+]?[0-9]+)?")


def _float(token):
    try:
        return float(token.replace("D", "E").replace("d", "e"))
    except ValueError:
        return None


def parse_frd(path):
    lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    datasets = {}
    current = None
    for raw in lines:
        line = raw.strip()
        if line.startswith("-4"):
            parts = line.split()
            if len(parts) >= 2:
                current = {"name": parts[1], "components": [], "values": {}}
                datasets[parts[1]] = current
            else:
                current = None
        elif line.startswith("-5") and current is not None:
            parts = line.split()
            if len(parts) >= 2:
                current["components"].append(parts[1])
        elif line.startswith("-1") and current is not None:
            tokens = NUMBER_RE.findall(line[2:])
            if len(tokens) >= 2:
                try:
                    nid = int(float(tokens[0]))
                except ValueError:
                    continue
                values = []
                for token in tokens[1:]:
                    value = _float(token)
                    if value is not None:
                        values.append(value)
                current["values"][nid] = values
        elif line.startswith("-3"):
            current = None
    displacements = _pick(datasets, ("DISP", "U", "DISPLACEMENT"))
    stress = _pick(datasets, ("STRESS", "S"))
    reactions = _pick(datasets, ("FORC", "RF", "REACTION"))
    return {
        "displacements": displacements,
        "stress": stress,
        "reactions": reactions,
        "datasets": datasets,
    }


def _pick(datasets, names):
    for name in names:
        if name in datasets:
            return dict(datasets[name]["values"])
    return {}


def _von_mises(values):
    if len(values) < 6:
        return 0.0
    sxx, syy, szz, sxy, syz, szx = values[:6]
    return (0.5 * ((sxx - syy) ** 2 + (syy - szz) ** 2 + (szz - sxx) ** 2)
            + 3.0 * (sxy ** 2 + syz ** 2 + szx ** 2)) ** 0.5


def max_stress(frd, nodeset=None, method="raw", radius=0.0, top_n=100):
    values = []
    stress = frd.get("stress", {})
    for nid, components in stress.items():
        if nodeset is not None and nid not in nodeset:
            continue
        values.append(_von_mises(components))
    if not values:
        return 0.0
    if method == "percentile":
        return percentile_stress(frd, nodeset=nodeset, p=99.95)
    if method in ("hotspot", "topn"):
        count = max(1, min(len(values), int(top_n or 100)))
        return sum(sorted(values)[-count:]) / count
    return max(values)


def percentile_stress(frd, nodeset=None, p=95.0):
    values = []
    for nid, components in frd.get("stress", {}).items():
        if nodeset is None or nid in nodeset:
            values.append(_von_mises(components))
    if not values:
        return 0.0
    values.sort()
    if len(values) == 1:
        return values[0]
    position = (len(values) - 1) * max(0.0, min(100.0, float(p))) / 100.0
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    fraction = position - lower
    return values[lower] * (1.0 - fraction) + values[upper] * fraction


def displacement(frd, node):
    return tuple(frd.get("displacements", {}).get(int(node), (0.0, 0.0, 0.0)))


def reaction(frd, nodeset=None):
    total = [0.0, 0.0, 0.0]
    for nid, values in frd.get("reactions", {}).items():
        if nodeset is not None and nid not in nodeset:
            continue
        for index in range(3):
            if index < len(values):
                total[index] += values[index]
    return tuple(total)


def rotation(frd, axis, refs):
    axis = [float(value) for value in axis]
    length = sum(value * value for value in axis) ** 0.5
    if length == 0 or len(refs) < 2:
        return 0.0
    axis = [value / length for value in axis]
    a = displacement(frd, refs[0])
    b = displacement(frd, refs[1])
    relative = [b[i] - a[i] for i in range(3)]
    dot = sum(relative[i] * axis[i] for i in range(3))
    projected = [relative[i] - dot * axis[i] for i in range(3)]
    magnitude = sum(value * value for value in projected) ** 0.5
    return magnitude


def parse_dat(path):
    lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    result = {"reaction_force": None, "reaction_moment": None, "bolt_forces": {}, "text": ""}
    for index, raw in enumerate(lines):
        lower = raw.lower()
        if "total force" in lower or "total reaction force" in lower:
            result["reaction_force"] = _next_numbers(lines, index + 1)
        elif "total moment" in lower or "total reaction moment" in lower:
            result["reaction_moment"] = _next_numbers(lines, index + 1)
    result["text"] = chr(10).join(lines)
    return result


def _next_numbers(lines, start):
    for raw in lines[start:start + 8]:
        values = []
        for token in raw.replace(",", " ").split():
            value = _float(token)
            if value is not None:
                values.append(value)
        if values:
            return tuple(values[:3])
    return None


def section_force(dat, name="BOLT_CUT"):
    text = dat.get("text", "") if isinstance(dat, dict) else ""
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if "statistics for surface set" in line and name in line:
            start = index
    if start is None:
        return 0.0
    for index in range(start, min(len(lines), start + 40)):
        if "area, normal force" in lines[index]:
            for raw in lines[index + 1:index + 6]:
                values = []
                for token in raw.replace(",", " ").split():
                    value = _float(token)
                    if value is not None:
                        values.append(value)
                if len(values) >= 2:
                    return float(values[1])
    return 0.0


def total_force(dat, name):
    """Return the last 'total force' vector printed for a node set."""
    text = dat.get("text", "") if isinstance(dat, dict) else ""
    lines = text.splitlines()
    found = (0.0, 0.0, 0.0)
    for index, line in enumerate(lines):
        if "total force" in line.lower() and name in line:
            values = _next_numbers(lines, index + 1)
            if values:
                found = values
    return found


def total_force_history(dat, name):
    """Every 'total force' vector printed for a node set, in print order (one per
    step/increment): history[0] is the first step, history[-1] equals total_force."""
    text = dat.get("text", "") if isinstance(dat, dict) else ""
    lines = text.splitlines()
    found = []
    for index, line in enumerate(lines):
        if "total force" in line.lower() and name in line:
            values = _next_numbers(lines, index + 1)
            if values:
                found.append(values)
    return found


def bolt_force(dat, bolt):
    if isinstance(bolt, dict):
        key = bolt.get("name") or bolt.get("id")
    else:
        key = str(bolt)
    forces = dat.get("bolt_forces", {}) if isinstance(dat, dict) else {}
    if key in forces:
        return float(forces[key])
    text = dat.get("text", "") if isinstance(dat, dict) else ""
    for line in text.splitlines():
        lower = line.lower()
        if key.lower() in lower or "bolt" in lower:
            values = []
            for token in line.replace(",", " ").split():
                value = _float(token)
                if value is not None:
                    values.append(value)
            if values:
                return float(values[-1])
    return 0.0


def mass(doc, parts, materials):
    total = 0.0
    for part in parts:
        obj = doc.getObject(part.name if hasattr(part, "name") else str(part))
        if obj is None or not hasattr(obj, "Shape"):
            continue
        material = getattr(obj, "OptiFEM_Material", None)
        density = None
        if isinstance(materials, dict):
            entry = materials.get(material)
            if isinstance(entry, dict):
                density = entry.get("density")
            elif entry is not None:
                density = getattr(entry, "density", None)
        if density is None:
            continue
        total += float(obj.Shape.Volume) * float(density) / 1.0e9
    return total


# ---------------------------------------------------------------------------
# T-238 (F-03): per-part peak von Mises stress and where the peak sits.
#
# The frd holds averaged nodal stresses. Each part is meshed on its own (the
# deck merges the part meshes without shared nodes), so the nodes of a part's
# elements (its *SOLID SECTION ELSET) carry that part's stresses only. The
# per-part peak is the raw maximum over those nodes (the same 'raw' measure as
# max_stress()). The location of the overall peak comes from the deck: the
# nodes of the contact surfaces (*SURFACE ... TYPE=ELEMENT used by a *CONTACT
# PAIR), the *BOUNDARY (fixed) and *CLOAD (load) nodes, and the external faces
# of the mesh (a face that belongs to one element only). A contact node that
# also lies on an external face outside the contact surface is the edge of the
# contact patch, the re-entrant corner where peak stress is singular.
# ---------------------------------------------------------------------------

# Corner + mid-side node indices (0-based) of each face, CalculiX numbering.
FACE_NODES = {
    4: {"S1": (0, 1, 2), "S2": (0, 3, 1), "S3": (1, 3, 2), "S4": (2, 3, 0)},
    10: {"S1": (0, 1, 2, 4, 5, 6), "S2": (0, 3, 1, 7, 8, 4),
         "S3": (1, 3, 2, 8, 9, 5), "S4": (2, 3, 0, 9, 7, 6)},
}
LOCATION_TEXT = {
    "contact edge": "at the edge of the contact patch (re-entrant corner)",
    "contact": "on the contact surface",
    "fixed support": "on the fixed support",
    "load": "on the loaded face",
    "bolt bearing": "under a bolt head or nut (bearing face of a beam bolt)",
    "free surface": "on a free surface",
    "interior": "inside the part",
}


def _keyword(line):
    head = line.split(",")[0].strip().upper()
    options = {}
    for item in line.split(",")[1:]:
        if "=" in item:
            key, value = item.split("=", 1)
            options[key.strip().upper()] = value.strip()
        elif item.strip():
            options[item.strip().upper()] = True
    return head, options


def _ints(line):
    out = []
    for token in line.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            out.append(int(float(token)))
        except ValueError:
            out.append(token)
    return out


def parse_deck(text):
    """The parts of a CalculiX deck the stress location needs (pure).

    Returns {nodes: {id: (x, y, z)}, elements: {id: (node ids)}, elsets,
    nsets: {name: [ids]}, surfaces: {name: [(element, face)]},
    contact_pairs: [(slave, master)], boundary: set, cload: set,
    sections: {elset: material}, ties: [{name, tolerance, slave, master}]
    (T-247), node_surfaces: {name: [node set names or node ids]}}."""
    deck = {"nodes": {}, "elements": {}, "elsets": {}, "nsets": {},
            "surfaces": {}, "contact_pairs": [], "boundary": set(),
            "cload": set(), "sections": {}, "ties": [], "node_surfaces": {}}
    mode = None
    target = None
    generate = False
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("**"):
            continue
        if line.startswith("*"):
            head, options = _keyword(line)
            mode = None
            target = None
            generate = bool(options.get("GENERATE"))
            if head == "*NODE":
                mode = "node"
            elif head == "*ELEMENT":
                mode = "element"
                target = options.get("ELSET")
                if target:
                    deck["elsets"].setdefault(target, [])
            elif head == "*ELSET":
                mode = "elset"
                target = options.get("ELSET")
                deck["elsets"].setdefault(target, [])
            elif head == "*NSET":
                mode = "nset"
                target = options.get("NSET")
                deck["nsets"].setdefault(target, [])
            elif head == "*SURFACE":
                mode = "surface"
                target = options.get("NAME")
                deck["surfaces"].setdefault(target, [])
                if str(options.get("TYPE") or "").upper() == "NODE":
                    # T-247: a node surface (tie slave): its node sets/ids.
                    mode = "node_surface"
                    deck["node_surfaces"].setdefault(target, [])
            elif head == "*TIE":
                # T-247: *TIE, NAME=..., POSITION TOLERANCE=...; then slave, master.
                mode = "tie"
                try:
                    tolerance = float(options.get("POSITION TOLERANCE"))
                except (TypeError, ValueError):
                    tolerance = None
                target = {"name": options.get("NAME"), "tolerance": tolerance}
            elif head == "*CONTACT PAIR":
                mode = "pair"
            elif head == "*BOUNDARY":
                mode = "boundary"
            elif head == "*CLOAD":
                mode = "cload"
            elif head == "*SOLID SECTION":
                elset = options.get("ELSET")
                if elset:
                    deck["sections"][elset] = options.get("MATERIAL")
            continue
        if mode == "node":
            values = line.split(",")
            try:
                deck["nodes"][int(values[0])] = tuple(float(v) for v in values[1:4])
            except (ValueError, IndexError):
                continue
        elif mode == "element":
            values = [v for v in _ints(line) if isinstance(v, int)]
            if len(values) >= 2:
                deck["elements"][values[0]] = tuple(values[1:])
                if target:
                    deck["elsets"][target].append(values[0])
        elif mode in ("elset", "nset"):
            values = _ints(line)
            bucket = deck["elsets" if mode == "elset" else "nsets"][target]
            if generate and len(values) >= 2 and all(isinstance(v, int) for v in values[:2]):
                step = values[2] if len(values) > 2 and isinstance(values[2], int) else 1
                bucket.extend(range(values[0], values[1] + 1, max(1, step)))
                continue
            for value in values:
                if isinstance(value, int):
                    bucket.append(value)
                else:
                    source = deck["elsets" if mode == "elset" else "nsets"].get(value)
                    bucket.extend(source or [])
        elif mode == "surface":
            values = [v.strip() for v in line.split(",")]
            if len(values) >= 2:
                try:
                    deck["surfaces"][target].append((int(values[0]), values[1].upper()))
                except ValueError:
                    continue
        elif mode == "node_surface":
            for value in _ints(line):
                deck["node_surfaces"][target].append(value)
        elif mode == "tie":
            values = [v.strip() for v in line.split(",") if v.strip()]
            if len(values) >= 2:
                deck["ties"].append(dict(target, slave=values[0], master=values[1]))
        elif mode == "pair":
            values = [v.strip() for v in line.split(",") if v.strip()]
            if len(values) >= 2:
                deck["contact_pairs"].append((values[0], values[1]))
        elif mode in ("boundary", "cload"):
            first = line.split(",")[0].strip()
            try:
                deck[mode].add(int(first))
            except ValueError:
                deck[mode].update(deck["nsets"].get(first) or [])
    # T-255: the bearing node sets of a beam bolt (distributing couplings) are the
    # bolt head/nut bearing faces: singular, so M1 treats them like a loaded face
    # (excluded within d), and the stress location names them.
    deck["bearing"] = set()
    for name in ("BEAR_TOP", "BEAR_BOT"):
        deck["bearing"].update(deck["nsets"].get(name) or [])
    deck["cload"].update(deck["bearing"])
    return deck


def frd_stress(path):
    """{node: [sxx, syy, szz, sxy, syz, szx]} from the STRESS block of an frd
    (reads only that block; used for results written before T-238)."""
    stress = {}
    inside = False
    with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            line = raw.strip()
            if line.startswith("-4"):
                parts = line.split()
                inside = len(parts) >= 2 and parts[1] in ("STRESS", "S")
                continue
            if not inside:
                continue
            if line.startswith("-3"):
                if stress:
                    break
                inside = False
                continue
            if line.startswith("-1"):
                tokens = NUMBER_RE.findall(line[2:])
                if len(tokens) < 2:
                    continue
                try:
                    nid = int(float(tokens[0]))
                except ValueError:
                    continue
                values = [_float(token) for token in tokens[1:]]
                stress[nid] = [value for value in values if value is not None]
    return stress


def _part_nodes(deck):
    """{part: set(node ids)} from the part ELSETs of the *SOLID SECTIONs."""
    parts = {}
    names = [name for name in deck["sections"] if name and name.upper() != "EALL"]
    for name in names:
        nodes = set()
        for eid in deck["elsets"].get(name) or []:
            nodes.update(deck["elements"].get(eid) or ())
        parts[name] = nodes
    return parts


def _face_nodes(element, face):
    table = FACE_NODES.get(len(element))
    if table is None or face not in table:
        return ()
    return tuple(element[index] for index in table[face] if index < len(element))


def contact_nodes(deck):
    """Nodes of the faces of every surface named in a *CONTACT PAIR."""
    names = set()
    for slave, master in deck["contact_pairs"]:
        names.update((slave, master))
    nodes = set()
    for name in names:
        for eid, face in deck["surfaces"].get(name) or []:
            element = deck["elements"].get(eid)
            if element:
                nodes.update(_face_nodes(element, face))
    return nodes


def _contact_faces(deck):
    names = set()
    for slave, master in deck["contact_pairs"]:
        names.update((slave, master))
    faces = set()
    for name in names:
        for eid, face in deck["surfaces"].get(name) or []:
            element = deck["elements"].get(eid)
            if element:
                corners = _face_nodes(element, face)[:3]
                if corners:
                    faces.add(frozenset(corners))
    return faces


def _external_faces_at(deck, node):
    """External faces (corner sets) that contain `node`: a face of an element
    holding the node that no other element shares."""
    owners = [eid for eid, element in deck["elements"].items() if node in element]
    faces = []
    for eid in owners:
        element = deck["elements"][eid]
        table = FACE_NODES.get(len(element)) or {}
        for face in table:
            corners = frozenset(_face_nodes(element, face)[:3])
            if node not in corners:
                continue
            shared = sum(1 for other in owners if other != eid
                         and corners.issubset(deck["elements"][other]))
            if not shared:
                faces.append(corners)
    return faces


def stress_location(deck, node, contact=None):
    """'contact edge' | 'contact' | 'fixed support' | 'load' | 'free surface'
    | 'interior' for one node (see the block comment above)."""
    contact = contact_nodes(deck) if contact is None else contact
    external = _external_faces_at(deck, node)
    if node in contact:
        contact_faces = _contact_faces(deck)
        if any(face not in contact_faces for face in external):
            return "contact edge"
        return "contact"
    if node in deck["boundary"]:
        return "fixed support"
    if node in (deck.get("bearing") or ()):
        return "bolt bearing"
    if node in deck["cload"]:
        return "load"
    return "free surface" if external else "interior"


def part_stress(stress, deck):
    """Per-part peak von Mises and the location of the overall peak.

    stress: {node: components} (frd 'stress'); deck: parse_deck(). Returns
    {"parts": {part: {"max_mpa", "node", "xyz", "material"}},
     "max": {"part", "node", "xyz", "value_mpa", "location", "on_contact",
             "text"} or None, "method": "raw nodal max per part ELSET"}."""
    parts = _part_nodes(deck)
    out = {"parts": {}, "max": None, "method": "raw nodal max per part ELSET"}
    best = None
    for part, nodes in sorted(parts.items()):
        peak_node, peak = None, None
        for nid in nodes:
            components = stress.get(nid)
            if components is None:
                continue
            value = _von_mises(components)
            if peak is None or value > peak:
                peak, peak_node = value, nid
        if peak is None:
            continue
        out["parts"][part] = {"max_mpa": peak, "node": peak_node,
                              "xyz": list(deck["nodes"].get(peak_node) or ()),
                              "material": deck["sections"].get(part)}
        if best is None or peak > best[1]:
            best = (part, peak, peak_node)
    if best is not None:
        contact = contact_nodes(deck)
        location = stress_location(deck, best[2], contact)
        out["max"] = {"part": best[0], "node": best[2], "value_mpa": best[1],
                      "xyz": list(deck["nodes"].get(best[2]) or ()),
                      "location": location, "on_contact": best[2] in contact,
                      "text": LOCATION_TEXT.get(location, location)}
    return out


def part_stress_files(inp_path, frd_path):
    """part_stress() from a run's job.inp and job.frd (None when missing)."""
    inp_path, frd_path = Path(inp_path), Path(frd_path)
    if not inp_path.is_file() or not frd_path.is_file():
        return None
    deck = parse_deck(inp_path.read_text(encoding="utf-8", errors="replace"))
    return part_stress(frd_stress(frd_path), deck)


def compact_part_stress(info):
    """The result.json form: {"max_stress_by_part_mpa": {...},
    "max_stress_location": {...}} (empty dict without parts)."""
    if not info or not info.get("parts"):
        return {}
    payload = {"max_stress_by_part_mpa": {part: round(float(item["max_mpa"]), 9)
                                          for part, item in info["parts"].items()}}
    if info.get("max"):
        top = info["max"]
        payload["max_stress_location"] = {
            "part": top["part"], "node": top["node"],
            "xyz": [round(float(v), 6) for v in top["xyz"]],
            "location": top["location"], "on_contact": bool(top["on_contact"]),
            "value_mpa": round(float(top["value_mpa"]), 9)}
    return payload


__all__ = ["parse_frd", "parse_dat", "max_stress", "percentile_stress",
           "displacement", "rotation", "reaction", "bolt_force", "total_force", "total_force_history", "mass",
           "parse_deck", "frd_stress", "part_stress", "part_stress_files",
           "contact_nodes", "stress_location", "compact_part_stress",
           "LOCATION_TEXT"]
