"""Part discovery and role/material metadata."""

from dataclasses import dataclass, field


@dataclass
class PartRef:
    name: str
    object: object = None
    role: str = "structure"
    material: str = ""
    mesh: dict = field(default_factory=dict)


CONTAINER_TYPES = {"App::Part", "App::DocumentObjectGroup"}


def _consumed_names(doc):
    """Names of nodes that must not become part rows.

    A PartDesign Body consumes its feature tree; the Body's tip is the final
    solid. App::Part containers are traversed, so the container itself is not a
    part either.
    """
    consumed = set()
    for obj in doc.Objects:
        type_id = getattr(obj, "TypeId", "")
        if type_id == "PartDesign::Body":
            for member in getattr(obj, "Group", None) or []:
                consumed.add(getattr(member, "Name", member))
            tip = getattr(obj, "Tip", None)
            if tip is not None:
                consumed.add(getattr(tip, "Name", tip))
        elif type_id in CONTAINER_TYPES:
            consumed.add(getattr(obj, "Name", obj))
    return consumed


def list_solids(doc):
    result = []
    consumed = _consumed_names(doc)
    for obj in doc.Objects:
        type_id = getattr(obj, "TypeId", "")
        if type_id in CONTAINER_TYPES or getattr(obj, "Name", "") in consumed:
            continue
        if type_id.startswith("PartDesign::") and type_id != "PartDesign::Body":
            continue
        shape = getattr(obj, "Shape", None)
        if shape is None:
            continue
        try:
            solids = list(shape.Solids)
        except Exception:
            solids = []
        if not solids:
            continue
        result.append(PartRef(obj.Name, obj, getattr(obj, "OptiFEM_Role", "structure"),
                              getattr(obj, "OptiFEM_Material", ""),
                              dict(getattr(obj, "OptiFEM_Mesh", {}) or {})))
    return result


def _ensure(obj, name, type_id):
    if name not in obj.PropertiesList:
        obj.addProperty(type_id, name, "OptiFEM")
    return name


def set_role(part, role):
    obj = part.object or part
    _ensure(obj, "OptiFEM_Role", "App::PropertyString")
    obj.OptiFEM_Role = str(role)
    part.role = str(role)


def set_material(part, material):
    obj = part.object or part
    _ensure(obj, "OptiFEM_Material", "App::PropertyString")
    obj.OptiFEM_Material = str(material)
    part.material = str(material)


def set_mesh_controls(part, settings):
    obj = part.object or part
    _ensure(obj, "OptiFEM_Mesh", "App::PropertyString")
    obj.OptiFEM_Mesh = str(settings)
    part.mesh = dict(settings)


# ---------------------------------------------------------------------------
# T-251 (G-016): material axis of an orthotropic part (parts[].material_axis).
#
#   {"kind": "global"}                     material 1/2/3 = global X/Y/Z
#   {"kind": "axis", "direction": [x,y,z]} material 1 = the given vector
#   {"kind": "cylinder_axis"}              material 1 = the axis of the part's
#                                          main cylinder, from the CAD of the
#                                          variant being solved (a bamboo
#                                          tube: its leg axis)
#
# The deck writes one *ORIENTATION, SYSTEM=RECTANGULAR per oriented part
# (deck.orientation_points): 1 = the direction, 2 and 3 two fixed directions
# across it. Each part gets its own card, so the two legs of a bent joint are
# oriented independently.
# ---------------------------------------------------------------------------

AXIS_KINDS = ("global", "axis", "cylinder_axis")
AXIS_ALIASES = {"cylindrical": "cylinder_axis"}
AXIS_ERROR = "P014"
PARALLEL_COS = 0.9995  # cylinder faces within ~1.8 deg share one axis


class MaterialAxisError(ValueError):
    pass


def _unit3(vector):
    values = [float(value) for value in vector]
    if len(values) != 3 or any(value != value or abs(value) == float("inf")
                               for value in values):
        raise ValueError("needs three finite numbers")
    length = sum(value * value for value in values) ** 0.5
    if length < 1e-12:
        raise ValueError("is the zero vector")
    return [value / length for value in values]


def canonical_direction(vector):
    """Unit vector with its largest component positive: an axis has no sign,
    so +v and -v give the same card."""
    unit = _unit3(vector)
    index = max(range(3), key=lambda i: (abs(unit[i]), -i))
    if unit[index] < 0:
        unit = [-value for value in unit]
    return [0.0 if value == 0 else value for value in unit]


def normalize_material_axis(spec, part="?"):
    """The validated {"kind", ["direction"]} of one parts[].material_axis.

    None/{} mean global. Raises MaterialAxisError (P014) naming the part."""
    if spec is None or spec == {}:
        return {"kind": "global"}
    if isinstance(spec, str):
        spec = {"kind": spec}
    if not isinstance(spec, dict):
        raise MaterialAxisError("%s: part %s material_axis must be an object, got %r"
                                % (AXIS_ERROR, part, spec))
    kind = AXIS_ALIASES.get(spec.get("kind"), spec.get("kind") or "global")
    if kind not in AXIS_KINDS:
        raise MaterialAxisError("%s: part %s material_axis kind %r is unknown "
                                "(use %s)" % (AXIS_ERROR, part, spec.get("kind"),
                                              ", ".join(AXIS_KINDS)))
    if kind != "axis":
        return {"kind": kind}
    try:
        direction = canonical_direction(spec.get("direction"))
    except (TypeError, ValueError) as exc:
        raise MaterialAxisError("%s: part %s material_axis 'axis' direction %r %s"
                                % (AXIS_ERROR, part, spec.get("direction"),
                                   exc if str(exc) else "is invalid"))
    return {"kind": "axis", "direction": direction}


def axis_problems(study):
    """Schema problems of every parts[].material_axis (study.validate)."""
    problems = []
    for index, part in enumerate((study or {}).get("parts") or []):
        if not isinstance(part, dict) or "material_axis" not in part:
            continue
        try:
            normalize_material_axis(part.get("material_axis"),
                                    part.get("name") or "parts[%d]" % index)
        except MaterialAxisError as exc:
            problems.append(str(exc))
    return problems


def study_part_axes(study):
    """{part: normalized axis} of the parts whose axis is not global (job)."""
    out = {}
    for part in (study or {}).get("parts") or []:
        if not isinstance(part, dict) or not part.get("name"):
            continue
        axis = normalize_material_axis(part.get("material_axis"), part.get("name"))
        if axis["kind"] != "global":
            out[str(part["name"])] = axis
    return out


def main_cylinder_axis(faces):
    """Axis of the largest cylindrical surface from [(axis, area)].

    Faces whose axes are parallel (either sign) are one group (a seam or a
    split face counts once with its total area); the group with the largest
    area wins (a tube's outer and bore faces beat cross holes). Returns the
    canonical unit direction, or None without a cylinder."""
    groups = []
    for axis, area in faces:
        try:
            direction = canonical_direction(axis)
            area = float(area)
        except (TypeError, ValueError):
            continue
        if not area > 0:
            continue
        for group in groups:
            dot = sum(a * b for a, b in zip(group["direction"], direction))
            if abs(dot) >= PARALLEL_COS:
                sign = 1.0 if dot >= 0 else -1.0
                group["sum"] = [s + sign * area * d
                                for s, d in zip(group["sum"], direction)]
                group["area"] += area
                break
        else:
            groups.append({"direction": direction, "area": area,
                           "sum": [area * d for d in direction]})
    if not groups:
        return None
    best = max(groups, key=lambda group: group["area"])
    return canonical_direction(best["sum"])


def cylinder_faces(shape):
    """[(axis, area)] of the cylindrical faces of a FreeCAD shape (duck typed:
    face.Surface is a Part.Cylinder with .Axis, face.Area)."""
    out = []
    for face in getattr(shape, "Faces", None) or []:
        surface = getattr(face, "Surface", None)
        name = type(surface).__name__ if surface is not None else ""
        if "Cylinder" not in name and getattr(surface, "TypeId", "") != "Part::GeomCylinder":
            continue
        axis = getattr(surface, "Axis", None)
        if axis is None:
            continue
        try:
            out.append(((float(axis.x), float(axis.y), float(axis.z))
                        if hasattr(axis, "x") else tuple(axis), float(face.Area)))
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def resolve_part_axes(part_axes, objects):
    """{part: material direction 1} for one variant (worker, T-251).

    part_axes: {part: normalized axis} (study_part_axes); objects: {part:
    FreeCAD object or shape}. A 'cylinder_axis' part without a cylindrical
    face is refused (P014): the solve never silently falls back to global."""
    out = {}
    for part in sorted(part_axes or {}):
        axis = normalize_material_axis(part_axes[part], part)
        if axis["kind"] == "global":
            continue
        if axis["kind"] == "axis":
            out[part] = list(axis["direction"])
            continue
        obj = (objects or {}).get(part)
        shape = getattr(obj, "Shape", obj)
        direction = main_cylinder_axis(cylinder_faces(shape)) if shape is not None else None
        if direction is None:
            raise MaterialAxisError(
                "%s: part %s uses material_axis 'cylinder_axis' but has no "
                "cylindrical face; use {'kind': 'axis', 'direction': [x, y, z]}"
                % (AXIS_ERROR, part))
        out[part] = direction
    return out


__all__ = ["PartRef", "list_solids", "set_role", "set_material", "set_mesh_controls",
           "AXIS_KINDS", "MaterialAxisError", "normalize_material_axis",
           "axis_problems", "study_part_axes", "canonical_direction",
           "main_cylinder_axis", "cylinder_faces", "resolve_part_axes"]
