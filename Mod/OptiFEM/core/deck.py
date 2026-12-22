"""CalculiX input-deck construction.

Units are the consistent mm-N-MPa-tonne set. Pure Python so deck encoding can
be unit-tested without FreeCAD or ccx.
"""

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple


class DeckError(ValueError):
    pass


@dataclass(frozen=True)
class Node:
    id: int
    x: float
    y: float
    z: float


@dataclass(frozen=True)
class Element:
    id: int
    type: str
    nodes: Tuple[int, ...]


ELEMENT_NODES = {
    "C3D4": 4, "C3D6": 6, "C3D8": 8,
    "C3D10": 10, "C3D15": 15, "C3D20": 20,
}


@dataclass
class Mesh:
    nodes: Dict[int, Node]
    elements: Dict[int, Element]
    node_sets: Dict[str, Set[int]] = field(default_factory=dict)
    element_sets: Dict[str, Set[int]] = field(default_factory=dict)

    def add_node_set(self, name: str, ids: Iterable[int]) -> None:
        self.node_sets.setdefault(name, set()).update(int(n) for n in ids)

    def add_element_set(self, name: str, ids: Iterable[int]) -> None:
        self.element_sets.setdefault(name, set()).update(int(n) for n in ids)

    def validate(self) -> None:
        if not self.nodes or not self.elements:
            raise DeckError("mesh needs nodes and elements")
        for eid, element in self.elements.items():
            if element.type not in ELEMENT_NODES:
                raise DeckError("unsupported element type %s" % element.type)
            if len(element.nodes) != ELEMENT_NODES[element.type]:
                raise DeckError("wrong node count for element %s" % eid)
            for nid in element.nodes:
                if nid not in self.nodes:
                    raise DeckError("element %s references missing node %s" % (eid, nid))


@dataclass
class Material:
    name: str
    E: Optional[float] = None
    nu: Optional[float] = None
    density: Optional[float] = None
    props: Dict[str, float] = field(default_factory=dict)

    @property
    def orthotropic(self) -> bool:
        return "E1" in self.props


@dataclass
class Deck:
    mesh: Mesh
    title: str = "OptiFEM S1"
    materials: Dict[str, Material] = field(default_factory=dict)
    steps: List[dict] = field(default_factory=list)
    outputs: Dict[str, str] = field(default_factory=dict)
    surfaces: List[dict] = field(default_factory=list)
    contacts: List[dict] = field(default_factory=list)
    pretensions: List[dict] = field(default_factory=list)
    beam_bolt: Optional[dict] = None
    # T-255: a solid bolt cut across its shank and tied by MPCs (fasteners.split_cut)
    split_bolt: Optional[dict] = None
    control_nodes: Dict[int, Tuple[float, float, float]] = field(default_factory=dict)
    part_materials: Dict[str, str] = field(default_factory=dict)
    # T-251: {part ELSET (or EALL): material direction 1} for orthotropic parts.
    part_orientations: Dict[str, Tuple[float, float, float]] = field(default_factory=dict)

    def write(self) -> str:
        self.mesh.validate()
        if not self.materials:
            raise DeckError("deck has no material")
        lines = ["*HEADING", self.title, "** units: mm, N, MPa, tonne"]
        _write_nodes(lines, self.mesh, self.control_nodes)
        _write_elements(lines, self.mesh)
        _write_sets(lines, self.mesh)
        _write_materials(lines, self.materials)
        _write_sections(lines, self.mesh, self.materials, self.part_materials,
                        self.part_orientations)
        if self.beam_bolt:
            _write_beam_bolt(lines, self.beam_bolt, self.materials)
        _write_surfaces(lines, self.surfaces)
        _write_contacts(lines, self.contacts)
        if self.split_bolt:
            _write_split_bolt(lines, self.split_bolt)
            _write_split_steps(lines, self.split_bolt)
        elif self.beam_bolt:
            _write_beam_pretension_steps(lines, self.beam_bolt)
        else:
            _write_pretensions(lines, self.pretensions)
            _write_pretension_steps(lines, self.pretensions)
        for step in self.steps:
            _write_step(lines, self.mesh, step, self.outputs, self.pretensions,
                        self.beam_bolt, self.split_bolt)
        return chr(10).join(lines) + chr(10)


def _fmt(value: float) -> str:
    value = float(value)
    if value == 0:
        value = 0.0
    return format(value, ".12g")


def _write_nodes(lines, mesh, control_nodes=None):
    lines.append("*NODE")
    for nid in sorted(mesh.nodes):
        node = mesh.nodes[nid]
        lines.append("%d, %s, %s, %s" % (nid, _fmt(node.x), _fmt(node.y), _fmt(node.z)))
    for nid in sorted(control_nodes or {}):
        x, y, z = control_nodes[nid]
        lines.append("%d, %s, %s, %s" % (nid, _fmt(x), _fmt(y), _fmt(z)))


def _write_elements(lines, mesh):
    groups = {}
    for element in mesh.elements.values():
        groups.setdefault(element.type, []).append(element)
    for etype in sorted(groups):
        lines.append("*ELEMENT, TYPE=%s, ELSET=EALL" % etype)
        for element in sorted(groups[etype], key=lambda item: item.id):
            lines.append("%d, %s" % (element.id, ", ".join(str(n) for n in element.nodes)))


def _write_sets(lines, mesh):
    lines.append("*NSET, NSET=NALL")
    _chunks(lines, sorted(mesh.nodes))
    for name in sorted(mesh.node_sets):
        lines.append("*NSET, NSET=%s" % name)
        _chunks(lines, sorted(mesh.node_sets[name]))
    for name in sorted(mesh.element_sets):
        lines.append("*ELSET, ELSET=%s" % name)
        _chunks(lines, sorted(mesh.element_sets[name]))


def _chunks(lines, ids):
    for start in range(0, len(ids), 16):
        lines.append(", ".join(str(i) for i in ids[start:start + 16]))


ORTHOTROPIC_KEYS = ("E1", "E2", "E3", "nu12", "nu13", "nu23", "G12", "G13", "G23")
# T-251 (G-016): the temperature of the one orthotropic data set. With a single
# temperature point CalculiX uses the constants at every temperature.
ORTHO_TEMPERATURE = 0.0


def orthotropic_card(name, props):
    """The *ELASTIC, TYPE=ENGINEERING CONSTANTS card lines of one material.

    CalculiX 2.21 reads exactly eight constants on the first data line
    (E1, E2, E3, nu12, nu13, nu23, G12, G13) and G23 plus the temperature on
    the second. Nine values on one line make ccx 2.21 crash with a
    segmentation fault and a 6 + 3 split stops it with '*ERROR reading
    *ELASTIC: not enough' (exit 201): the two T-104..T-106 failures (T-251).
    Inadmissible constants are refused here, never handed to the solver."""
    missing = [key for key in ORTHOTROPIC_KEYS if key not in props]
    if missing:
        raise DeckError("orthotropic material %s is incomplete (missing %s)"
                        % (name, ", ".join(missing)))
    from . import materials as materials_mod
    problems = materials_mod.orthotropic_problems(props)
    if problems:
        raise DeckError("orthotropic material %s is not physically admissible: %s"
                        % (name, "; ".join(problems)))
    values = [_fmt(props[key]) for key in ORTHOTROPIC_KEYS]
    return ["*ELASTIC, TYPE=ENGINEERING CONSTANTS",
            ", ".join(values[:8]),
            "%s, %s" % (values[8], _fmt(ORTHO_TEMPERATURE))]


def _write_materials(lines, materials):
    for name in sorted(materials):
        material = materials[name]
        lines.append("*MATERIAL, NAME=%s" % name)
        if material.orthotropic:
            lines.extend(orthotropic_card(name, material.props))
        else:
            if material.E is None or material.nu is None:
                raise DeckError("isotropic material %s needs E and nu" % name)
            lines.append("*ELASTIC")
            lines.append("%s, %s" % (_fmt(material.E), _fmt(material.nu)))
        expansion = material.props.get("thermal_expansion")
        if expansion is not None:
            # One coefficient is an isotropic expansion for either elastic
            # model (TYPE=ORTHO would need three values).
            lines.append("*EXPANSION")
            lines.append(_fmt(expansion))
        if material.density is not None:
            lines.append("*DENSITY")
            lines.append(_fmt(material.density))


def _unit(vector, what="direction"):
    try:
        values = [float(value) for value in vector]
    except (TypeError, ValueError):
        raise DeckError("%s must be three numbers, got %r" % (what, vector))
    if len(values) != 3 or any(value != value or abs(value) == float("inf")
                               for value in values):
        raise DeckError("%s must be three finite numbers, got %r" % (what, vector))
    length = sum(value * value for value in values) ** 0.5
    if length < 1e-12:
        raise DeckError("%s must not be the zero vector" % what)
    return tuple(value / length for value in values)


def orientation_points(direction):
    """(a, b) of a *ORIENTATION, SYSTEM=RECTANGULAR whose local 1 axis is
    `direction`: a = the unit direction, b = the global axis least aligned
    with it, made orthogonal to a (local 2); local 3 = 1 x 2. Deterministic,
    so one direction always gives the same card."""
    a = _unit(direction)
    index = min(range(3), key=lambda i: (abs(a[i]), i))
    helper = [0.0, 0.0, 0.0]
    helper[index] = 1.0
    dot = sum(a[i] * helper[i] for i in range(3))
    b = _unit([helper[i] - dot * a[i] for i in range(3)], "orientation helper")
    return a, b


def orientation_name(part):
    return ("OR_%s" % part)[:80]


def _oriented_parts(part_materials, materials, orientations):
    """{elset: direction} of the parts that get an *ORIENTATION: an
    orthotropic material and a direction. An isotropic part never gets one,
    so isotropic decks stay byte-identical (T-251)."""
    out = {}
    for part, direction in sorted((orientations or {}).items()):
        if direction is None:
            continue
        name = part_materials.get(part) if part_materials else (
            next(iter(materials)) if len(materials) == 1 and part == "EALL" else None)
        material = materials.get(name) if name else None
        if material is not None and material.orthotropic:
            out[part] = _unit(direction, "material axis of %s" % part)
    return out


def _write_orientations(lines, oriented):
    for part in sorted(oriented):
        a, b = orientation_points(oriented[part])
        lines.append("*ORIENTATION, NAME=%s, SYSTEM=RECTANGULAR" % orientation_name(part))
        lines.append(", ".join(_fmt(round(value, 12)) for value in a + b))


def _section_line(part, material, oriented):
    line = "*SOLID SECTION, ELSET=%s, MATERIAL=%s" % (part, material)
    if part in oriented:
        line += ", ORIENTATION=%s" % orientation_name(part)
    return line


AGGREGATE_ELSETS = ("EALL",)


def _write_sections(lines, mesh, materials, part_materials, orientations=None):
    """One *SOLID SECTION per part with that part's own material (G-065).

    The part ELSETs come from the per-part mesh identity (merge_part_meshes).
    Every element must belong to exactly one part with a resolved material;
    a gap is an error naming the part, never a fallback to another material.
    A deck with a single material and no part map keeps one EALL section.
    """
    if not part_materials:
        if len(materials) != 1:
            raise DeckError("deck has %d materials (%s) but no part-to-material map; "
                            "assign a material to every part"
                            % (len(materials), ", ".join(sorted(materials))))
        oriented = _oriented_parts({}, materials, orientations)
        _write_orientations(lines, oriented)
        lines.append(_section_line("EALL", next(iter(materials)), oriented))
        return
    for part in sorted(part_materials):
        material = part_materials[part]
        if not material or material not in materials:
            raise DeckError("part %s: material %r is not resolved; assign a material "
                            "from the materials file" % (part, material))
        if part not in mesh.element_sets or not mesh.element_sets[part]:
            raise DeckError("part %s has a material but no meshed elements" % part)
    meshed = [name for name in sorted(mesh.element_sets)
              if name not in AGGREGATE_ELSETS and name not in part_materials]
    if meshed:
        raise DeckError("part(s) %s have no assigned material; assign a material "
                        "to every part" % ", ".join(meshed))
    owner = {}
    for part in sorted(part_materials):
        for eid in mesh.element_sets[part]:
            if eid in owner:
                raise DeckError("element %d belongs to parts %s and %s"
                                % (eid, owner[eid], part))
            owner[eid] = part
    orphans = sorted(set(mesh.elements) - set(owner))
    if orphans:
        raise DeckError("%d element(s) belong to no part (first %d); assign a "
                        "material to every part" % (len(orphans), orphans[0]))
    oriented = _oriented_parts(part_materials, materials, orientations)
    _write_orientations(lines, oriented)
    for part in sorted(part_materials):
        lines.append(_section_line(part, part_materials[part], oriented))


def _write_surfaces(lines, surfaces):
    for surface in surfaces:
        name = surface.get("name")
        faces = surface.get("faces", [])
        if not name:
            raise DeckError("surface needs a name")
        lines.append("*SURFACE, NAME=%s, TYPE=ELEMENT" % name)
        for element_id, face in faces:
            lines.append("%d, S%d" % (int(element_id), int(face)))


def _write_contacts(lines, contacts):
    for index, contact in enumerate(contacts, 1):
        if not isinstance(contact, dict):
            raise DeckError("contact %d must be an object with type/master/slave, "
                            "got %s" % (index, type(contact).__name__))
        kind = str(contact.get("type", "tie")).lower()
        name = contact.get("name") or "CONTACT_%d" % index
        if kind in ("tie", "bonded"):
            slave = contact.get("slave")
            master = contact.get("master")
            if not slave or not master:
                raise DeckError("tie %s needs slave and master surfaces" % name)
            tolerance = contact.get("position_tolerance", 0.01)
            lines.append("*TIE, NAME=%s, POSITION TOLERANCE=%s" % (name, _fmt(tolerance)))
            lines.append("%s, %s" % (slave, master))
        elif kind in ("contact", "frictionless", "rough", "nosep"):
            lines.append("*CONTACT PAIR, INTERACTION=INT_%d, TYPE=%s" % (index, kind.upper()))
            lines.append("*SURFACE INTERACTION, NAME=INT_%d" % index)
            if "friction" in contact:
                lines.append("*FRICTION")
                lines.append(_fmt(contact["friction"]))
        elif kind != "ignore":
            raise DeckError("unsupported contact type %s" % kind)


def _write_pretensions(lines, pretensions):
    for bolt in pretensions:
        surface = bolt.get("surface")
        node = bolt.get("node")
        if not surface or node is None:
            raise DeckError("pretension needs surface and node")
        lines.append("*PRE-TENSION SECTION, SURFACE=%s, NODE=%d" % (surface, int(node)))
        normal = bolt.get("normal")
        if normal:
            lines.append(", ".join(_fmt(value) for value in normal))
    if pretensions:
        lines.extend(["*NSET, NSET=PRET", str(int(pretensions[0]["node"]))])


def _write_beam_bolt(lines, bolt, materials=None):
    element = int(bolt["element"])
    first, second = (int(value) for value in bolt["nodes"])
    knot_top, knot_bot = (int(value) for value in bolt["knots"])
    control = int(bolt["control"])
    set_top = bolt["set_top"]
    set_bot = bolt["set_bot"]
    section = bolt.get("section", [2.0, 2.0])
    direction = bolt.get("direction", [1.0, 0.0, 0.0])
    material = bolt.get("material") or (sorted(materials) if materials else ["MAT"])[0]
    lines.append("*ELEMENT, TYPE=B31, ELSET=EBEAM")
    lines.append("%d, %d, %d" % (element, first, second))
    lines.append("*ELEMENT, TYPE=DCOUP3D, ELSET=ECOUP_TOP")
    lines.append("%d, %d" % (int(bolt.get("element_top", element + 100)), knot_top))
    lines.append("*ELEMENT, TYPE=DCOUP3D, ELSET=ECOUP_BOT")
    lines.append("%d, %d" % (int(bolt.get("element_bot", element + 101)), knot_bot))
    # T-255: SECTION=CIRC takes the radius (one number); RECT (the T-029 spike) two sides.
    section_type = str(bolt.get("section_type") or "RECT").upper()
    if section_type not in ("RECT", "CIRC"):
        raise DeckError("beam bolt section_type %r is not RECT or CIRC" % section_type)
    lines.append("*BEAM SECTION, ELSET=EBEAM, MATERIAL=%s, SECTION=%s" % (material, section_type))
    if section_type == "CIRC":
        lines.append(_fmt(section[0]))
    else:
        lines.append("%s, %s" % (_fmt(section[0]), _fmt(section[1])))
    lines.append(", ".join(_fmt(value) for value in direction))
    lines.append("*PRE-TENSION SECTION, ELEMENT=%d, NODE=%d" % (element, control))
    lines.append(", ".join(_fmt(value) for value in bolt.get("axis", [0.0, 0.0, 1.0])))
    lines.append("*DISTRIBUTING COUPLING, ELSET=ECOUP_TOP")
    lines.append("%s, 1." % set_top)
    lines.append("*DISTRIBUTING COUPLING, ELSET=ECOUP_BOT")
    lines.append("%s, 1." % set_bot)
    for knot, node in ((knot_top, second), (knot_bot, first)):
        lines.append("*EQUATION")
        for dof in (1, 2, 3):
            lines.append("2")
            lines.append("%d, %d, 1., %d, %d, -1." % (knot, dof, node, dof))


def _write_split_bolt(lines, bolt):
    """T-255: MPCs tying the two sides of a cut solid bolt (fasteners.split_cut).

    Per node pair (a below the cut, b its copy above): u_b,i - u_a,i = -n_i u_c, u_c the
    first DOF of the control node (a positive force on it puts the shank in tension); the
    control node's other DOFs are held."""
    control = int(bolt["control"])
    axis = [float(v) for v in bolt.get("axis", [0.0, 0.0, 1.0])]
    lines.append("*BOUNDARY")
    lines.append("%d, 2, 3" % control)
    for a, b in bolt["pairs"]:
        for dof in (1, 2, 3):
            factor = axis[dof - 1]
            if abs(factor) > 1e-12:
                lines.extend(["*EQUATION", "3",
                              "%d, %d, 1., %d, %d, -1., %d, 1, %s" % (
                                  b, dof, a, dof, control, _fmt(factor))])
            else:
                lines.extend(["*EQUATION", "2",
                              "%d, %d, 1., %d, %d, -1." % (b, dof, a, dof)])


def _write_split_steps(lines, bolt):
    # LIMITATION (T-257, F-08): the preload is FORCE-controlled, not displacement-locked. The
    # CLOAD set in the first step stays on the control node in every later step (CalculiX
    # keeps a load until it is changed), so the bolt force stays pinned at the preload under
    # external load: it does not rise, and a joint that would separate is not detected.
    # This capability therefore cannot report a bolt-load-factor increase or joint
    # separation. A displacement lock (fix the control DOF after the preload step) is a
    # separate, future task.
    control = int(bolt["control"])
    preload = float(bolt.get("preload_N", 0.0))
    name = bolt["set_b"]
    lines.extend(["*STEP", "*STATIC", "*CLOAD", "%d, 1, %s" % (control, _fmt(preload)),
                  "*NODE PRINT, NSET=%s, TOTALS=YES" % name, "RF",
                  "*NODE FILE", "U", "*END STEP"])
    lines.extend(["*STEP", "*STATIC", "*NODE PRINT, NSET=%s, TOTALS=YES" % name, "RF",
                  "*NODE FILE", "U", "*END STEP"])


def _write_beam_pretension_steps(lines, bolt):
    # LIMITATION (T-257, F-08): the preload is FORCE-controlled, not displacement-locked.
    # The bolt force printed on BEAR_TOP/BEAR_BOT is identical at the preload step, the hold
    # step and the load step (evidence/T-255 job.dat): it stays pinned at the preload under
    # external load and does not rise, and a joint that would separate is not detected.
    # This capability therefore cannot report a bolt-load-factor increase or joint
    # separation. A displacement lock is a separate, future task.
    control = int(bolt["control"])
    preload = float(bolt.get("preload_N", 0.0))
    set_top = bolt["set_top"]
    set_bot = bolt["set_bot"]
    lines.extend(["*STEP", "*STATIC", "*CLOAD",
                  "%d, 1, %s" % (control, _fmt(preload))])
    for name in (set_top, set_bot):
        lines.extend(["*NODE PRINT, NSET=%s, TOTALS=YES" % name, "RF"])
    lines.extend(["*NODE FILE", "U", "*END STEP"])
    lines.extend(["*STEP", "*STATIC"])
    for name in (set_top, set_bot):
        lines.extend(["*NODE PRINT, NSET=%s, TOTALS=YES" % name, "RF"])
    lines.extend(["*NODE FILE", "U", "*END STEP"])


def _write_pretension_steps(lines, pretensions):
    # LIMITATION (T-257, F-08; legacy pretension dict): the preload is FORCE-controlled, not displacement-locked. The
    # CLOAD set in the first step stays on the pretension node in every later step (CalculiX
    # keeps a load until it is changed), so the bolt force stays pinned at the preload under
    # external load: it does not rise, and a joint that would separate is not detected.
    # This capability therefore cannot report a bolt-load-factor increase or joint
    # separation. A displacement lock (fix the control DOF after the preload step) is a
    # separate, future task.
    for bolt in pretensions:
        node = int(bolt["node"])
        surface = bolt["surface"]
        preload = float(bolt.get("preload_N", bolt.get("preload", 0.0)))
        lines.extend(["*STEP", "*STATIC", "*CLOAD", "%d, 1, %s" % (node, _fmt(preload)),
                      "*NODE PRINT, NSET=PRET", "RF",
                      "*SECTION PRINT, SURFACE=%s, NAME=BOLTSEC" % surface, "SOF",
                      "*END STEP"])
        lines.extend(["*STEP", "*STATIC",
                      "*NODE PRINT, NSET=PRET", "RF",
                      "*SECTION PRINT, SURFACE=%s, NAME=BOLTSEC" % surface, "SOF",
                      "*END STEP"])


DOF_NAMES = ("ux", "uy", "uz", "rx", "ry", "rz")


def _dof_numbers(spec):
    """Normalise a DOF spec (int, name, or mixed list) to sorted 1-based numbers."""
    if spec is None:
        return []
    if isinstance(spec, int):
        return [spec]
    if isinstance(spec, str):
        spec = [spec]
    numbers = []
    for item in spec:
        if isinstance(item, int):
            numbers.append(item)
            continue
        name = str(item).strip().lower()
        if name not in DOF_NAMES:
            raise DeckError("unknown DOF %r (use ux/uy/uz/rx/ry/rz)" % item)
        numbers.append(DOF_NAMES.index(name) + 1)
    return sorted(set(numbers))


GRAVITY = 9.81  # m/s^2: one shared constant (T-258, G-147); ui/model.py imports it.


def load_force_N(load):
    """Force magnitude of a load in newtons (T-258, G-147).

    A "weight" load carries a mass in kg and becomes mass x GRAVITY newtons
    here, the one place a load turns into *CLOAD values; every other type is
    already a force in N and is returned unchanged.
    """
    magnitude = float(load.get("magnitude", 0.0))
    if str(load.get("type", "")).lower() == "weight":
        magnitude *= GRAVITY
    return magnitude


def _load_components(load, node_set):
    """(dof, factor) pairs for a load; a direction vector sets the DOF itself.

    G-064 (operator decision, T-210): the force vector is
    magnitude x unit(direction) for every direction, single-axis included, so
    [-1,0,0] with magnitude 1000 is -1000 N in X. This replaces the T-148 rule
    where a single-axis direction only selected the DOF.
    """
    direction = load.get("direction")
    if direction is not None:
        values = [float(value) for value in list(direction)[:3]]
        if len(values) < 3:
            raise DeckError("load %s needs a 3-component direction" % node_set)
        length = sum(value * value for value in values) ** 0.5
        if length == 0.0 or length != length:
            raise DeckError("load %s has an all-zero direction vector; set a "
                            "nonzero direction" % node_set)
        return [(index + 1, value / length) for index, value in enumerate(values)
                if value != 0.0]
    dof = load.get("dof", 3)
    numbers = _dof_numbers(dof)
    if len(numbers) != 1:
        raise DeckError("load %s needs one DOF or a direction vector" % node_set)
    return [(numbers[0], 1.0)]


def _write_step(lines, mesh, step, outputs, pretensions, beam_bolt=None, split_bolt=None):
    lines.append("*STEP")
    lines.append("*STATIC")
    if step.get("boundaries"):
        lines.append("*BOUNDARY")
    for boundary in step.get("boundaries") or []:
        node_set = boundary.get("node_set") or boundary.get("set")
        if not node_set or node_set not in mesh.node_sets:
            raise DeckError("unknown boundary node set: %s" % node_set)
        dofs = _dof_numbers(boundary.get("dof"))
        if not dofs:
            raise DeckError("boundary %s names no DOF" % node_set)
        value = boundary.get("value", 0.0)
        for dof in dofs:
            for nid in sorted(mesh.node_sets[node_set]):
                lines.append("%d, %d, %d, %s" % (nid, int(dof), int(dof), _fmt(value)))
    if step.get("loads"):
        lines.append("*CLOAD")
    for load in step.get("loads") or []:
        node_set = load.get("node_set") or load.get("set")
        if not node_set or node_set not in mesh.node_sets:
            raise DeckError("unknown load node set: %s" % node_set)
        nodes = sorted(mesh.node_sets[node_set])
        if not nodes:
            raise DeckError("load node set is empty: %s" % node_set)
        magnitude = load_force_N(load)
        if load.get("total", True):
            magnitude /= len(nodes)
        for dof, factor in _load_components(load, node_set):
            for nid in nodes:
                lines.append("%d, %d, %s" % (nid, dof, _fmt(magnitude * factor)))
    if step.get("nlgeom", False):
        lines.append("*NLGEOM")
    for line in outputs.get("node_file", ["U", "RF"]):
        lines.append("*NODE FILE")
        lines.append(line)
    for line in outputs.get("el_file", ["S"]):
        lines.append("*EL FILE")
        lines.append(line)
    fixed_sets = sorted({(b.get("node_set") or b.get("set")) for b in step.get("boundaries") or [] if (b.get("node_set") or b.get("set"))})
    for node_set in fixed_sets:
        lines.append("*NODE PRINT, NSET=%s, TOTALS=YES" % node_set)
        lines.append("RF")
    if not beam_bolt:
        for bolt in pretensions:
            lines.append("*SECTION PRINT, SURFACE=%s, NAME=BOLTSEC" % bolt["surface"])
            lines.append("SOF")
    if split_bolt:
        lines.append("*NODE PRINT, NSET=%s, TOTALS=YES" % split_bolt["set_b"])
        lines.append("RF")
    if beam_bolt:
        for name in (beam_bolt["set_top"], beam_bolt["set_bot"]):
            lines.append("*NODE PRINT, NSET=%s, TOTALS=YES" % name)
            lines.append("RF")
    lines.append("*END STEP")


def add_material(deck: Deck, name: str, props: Mapping[str, float], axis=None) -> None:
    values = {key: float(value) for key, value in props.items() if isinstance(value, (int, float))}
    deck.materials[name] = Material(
        name=name, E=values.get("E"), nu=values.get("nu"),
        density=values.get("density"), props=values,
    )


def add_pretension(deck: Deck, bolt: dict) -> None:
    deck.pretensions.append(dict(bolt))


def add_step(deck: Deck, loads: Sequence[dict], constraints: Sequence[dict]) -> None:
    deck.steps.append({"loads": list(loads), "boundaries": list(constraints)})


def add_outputs(deck: Deck) -> None:
    if not deck.outputs:
        deck.outputs = {"node_file": ["U", "RF"], "el_file": ["S"]}


def build(study: dict, variant: Optional[dict] = None, mesh: Optional[Mesh] = None, contacts=None) -> str:
    variant = variant or {}
    mesh = mesh or study.get("mesh")
    if not isinstance(mesh, Mesh):
        raise DeckError("build() needs a deck.Mesh")
    deck = Deck(mesh=mesh, title=str(study.get("title", "OptiFEM S1")))
    materials = study.get("materials")
    if materials is None and study.get("material"):
        material = study["material"]
        materials = {material.get("name", "MAT"): material}
    for name, props in (materials or {}).items():
        add_material(deck, str(name), props)
    if not deck.materials:
        raise DeckError("study has no material")
    steps = variant.get("steps") or study.get("steps")
    if steps is None:
        steps = [{
            "loads": variant.get("loads", study.get("loads", [])),
            "boundaries": variant.get("boundaries", study.get("boundaries", [])),
        }]
    deck.steps = [dict(step) for step in steps]
    deck.part_materials = {str(part): str(name) if name else ""
                           for part, name in (study.get("part_materials") or {}).items()}
    deck.part_orientations = {str(part): direction for part, direction
                              in (study.get("part_orientations") or {}).items()
                              if direction is not None}
    deck.surfaces = list(study.get("surfaces") or [])
    deck.contacts = list(contacts or study.get("contacts") or [])
    deck.pretensions = list(study.get("pretensions") or [])
    deck.beam_bolt = study.get("beam_bolt")
    deck.split_bolt = study.get("split_bolt")
    if deck.split_bolt:
        deck.control_nodes = {int(key): tuple(value)
                              for key, value in (study.get("beam_nodes") or {}).items()}
    elif deck.beam_bolt:
        deck.control_nodes = {int(key): tuple(value)
                              for key, value in (study.get("beam_nodes") or {}).items()}
    elif deck.pretensions:
        deck.control_nodes = {1000000: (0.0, 0.0, 0.0)}
    deck.outputs = {"node_file": ["U", "RF"], "el_file": ["S"]}
    return deck.write()


__all__ = ["Deck", "DeckError", "Element", "Material", "Mesh", "Node",
           "ORTHOTROPIC_KEYS", "orthotropic_card", "orientation_points", "add_material", "add_outputs", "add_pretension", "add_step", "build"]
