"""Per-part mass: sum over parts of V_part x rho_part (G-098).

Each part is weighted by the density of its own material (G-092). A part with
no assigned material uses the study-level material. A referenced part whose
material is unknown, or whose density is missing or not positive, raises
MassError (P012) naming the part and the material: the mass is never computed
from a silent 0 or a mean density.

Units: volumes in mm3, densities in kg/m3 (materials.csv), mass in kg.
Importable without FreeCAD.
"""

MM3_TO_M3 = 1.0e-9


class MassError(ValueError):
    """A part's density cannot be determined (taxonomy P012)."""


def _field(material, key):
    if isinstance(material, dict):
        return material.get(key)
    return getattr(material, key, None)


def density_of(material):
    if material is None:
        return None
    try:
        value = float(_field(material, "density"))
    except (TypeError, ValueError):
        return None
    if value != value or value <= 0.0:  # NaN or non-positive
        return None
    return value


def part_densities(parts, materials=None, part_materials=None, fallback=None):
    """{part: density kg/m3} for every part, from that part's own material.

    materials: {material name: row with "density"}; part_materials:
    {part: material name}; fallback: the study-level material, used only for a
    part with no assignment.
    """
    materials = materials or {}
    part_materials = part_materials or {}
    densities = {}
    for part in parts:
        name = part_materials.get(part)
        if name:
            if name not in materials:
                raise MassError(
                    "P012: part %r uses material %r, which is not in the materials "
                    "table (%s); its mass cannot be computed"
                    % (part, name, ", ".join(sorted(materials)) or "empty"))
            material = materials[name]
        else:
            material = fallback
            name = str(_field(fallback, "name") or "study material") \
                if fallback is not None else "study material"
        density = density_of(material)
        if density is None:
            raise MassError(
                "P012: part %r material %r has no positive density (kg/m3); "
                "set density in the materials table" % (part, name))
        densities[part] = density
    return densities


def mass_kg(volumes_mm3, densities):
    """Sum of V_i (mm3) x rho_i (kg/m3) x 1e-9 over the parts in volumes_mm3."""
    total = 0.0
    for part, volume in volumes_mm3.items():
        if part not in densities:
            raise MassError("P012: part %r has no density for its mass" % (part,))
        total += float(volume) * float(densities[part])
    return total * MM3_TO_M3


def shape_volumes(doc, names, solids=None):
    """CAD shape volume (mm3) of each named part: mesh independent (T-232).

    `solids` is an optional list of part references (objects with .name and
    .object, as core.parts.list_solids returns); a name not found there is
    looked up with doc.getObject. Parts without a positive Shape.Volume are
    left out. Duck-typed: needs no FreeCAD import.
    """
    volumes = {}
    objects = {}
    for ref in solids or []:
        objects[getattr(ref, "name", "")] = getattr(ref, "object", None)
    for name in names or []:
        obj = objects.get(name)
        if obj is None and doc is not None:
            try:
                obj = doc.getObject(name)
            except Exception:
                obj = None
        shape = getattr(obj, "Shape", None) if obj is not None else None
        try:
            volume = float(getattr(shape, "Volume", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if volume > 0.0:
            volumes[name] = volume
    return volumes


def study_part_densities(study, materials=None, parts=None):
    """part_densities() for a study document (study.parts[].material).

    materials is the resolved materials table ({name: row}); when it is None,
    only the inline study.material is known, so a part naming another material
    raises MassError.
    """
    fallback = study.get("material") or {}
    table = dict(materials or {})
    fallback_name = _field(fallback, "name")
    if fallback_name and str(fallback_name) not in table:
        table[str(fallback_name)] = fallback
    part_materials = {}
    names = []
    for part in study.get("parts") or []:
        name = str(part.get("name") or "")
        if not name:
            continue
        names.append(name)
        if part.get("material"):
            part_materials[name] = str(part["material"])
    if parts is not None:
        names = list(parts)
    return part_densities(names, table, part_materials, fallback)


__all__ = ["MassError", "density_of", "part_densities", "mass_kg", "study_part_densities",
           "shape_volumes"]
