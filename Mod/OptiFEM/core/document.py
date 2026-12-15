"""FreeCAD document copy, parameter binding, and geometry validation."""

import shutil
import tempfile
from builtins import property as _property
from dataclasses import dataclass, field
from pathlib import Path


NUMERIC_PROPERTIES = (
    "App::PropertyFloat",
    "App::PropertyInteger",
    "App::PropertyLength",
    "App::PropertyQuantity",
    "App::PropertyDistance",
    "App::PropertyFloatConstraint",
)

SKETCH_TYPES = ("Sketcher::SketchObject",)

# Attachment indices, not design parameters.
SKIP_PROPERTIES = {"MapPathParameter"}


def _is_read_only(obj, prop):
    try:
        status = obj.getPropertyStatus(prop)
    except Exception:
        return False
    return "ReadOnly" in [str(item) for item in (status or ())]


@dataclass(frozen=True)
class ParameterRef:
    name: str
    kind: str
    object: str
    property: str = ""
    alias: str = ""
    index: int = -1

    @_property
    def key(self):
        """Stable identifier: object, kind, and alias or constraint index."""
        if self.kind == "sketch_constraint":
            return "%s.%s[%d]" % (self.object, self.name, self.index)
        if self.kind == "spreadsheet":
            return "%s.%s" % (self.object, self.alias or self.property or self.name)
        return "%s.%s" % (self.object, self.property or self.name)


@dataclass
class Binding:
    ref: ParameterRef
    value: object = None
    fixed: bool = False


@dataclass
class GeometryReport:
    ok: bool
    solid_count: int
    messages: list = field(default_factory=list)
    volumes: list = field(default_factory=list)
    bbox: tuple = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)


def open_base(path, workdir=None):
    """Copy a source document to a work directory and open the copy."""
    import FreeCAD

    source = Path(path).resolve()
    if not source.is_file():
        raise FileNotFoundError(str(source))
    target_dir = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="optifem-run-"))
    target_dir.mkdir(parents=True, exist_ok=True)
    copy_path = target_dir / source.name
    if copy_path.resolve() == source:
        raise ValueError("refusing to open the source document in place")
    shutil.copy2(source, copy_path)
    return FreeCAD.openDocument(str(copy_path))


def save_as(doc, path, source=None):
    """Save a bound copy; refuse to overwrite the source document."""
    target = Path(path).resolve()
    if source is not None and target == Path(source).resolve():
        raise ValueError("refusing to save over the source document")
    doc.saveAs(str(target))
    return target


def _alias_cells(obj):
    """Cells that carry an alias (0.21 has no getAliases)."""
    method = getattr(obj, "getUsedCells", None) or getattr(obj, "getNonEmptyCells", None)
    if method is None:
        return []
    try:
        cells = list(method())
    except Exception:
        return []
    result = []
    for cell in cells:
        if isinstance(cell, (list, tuple)) and cell:
            result.append(str(cell[0]))
        else:
            result.append(str(cell))
    return result


def _aliases(obj):
    try:
        return [str(alias) for alias in obj.getAliases()]
    except Exception:
        pass
    aliases = []
    for cell in _alias_cells(obj):
        try:
            alias = obj.getAlias(cell)
        except Exception:
            alias = None
        if alias:
            aliases.append(str(alias))
    return aliases


def _sketch_refs(obj):
    refs = []
    constraints = getattr(obj, "Constraints", None) or []
    for index, constraint in enumerate(constraints):
        name = str(getattr(constraint, "Name", "") or "")
        if not name:
            continue
        if not hasattr(obj, "getDatum") or not hasattr(obj, "setDatum"):
            continue
        refs.append(ParameterRef(name, "sketch_constraint", obj.Name,
                                 property=str(getattr(constraint, "Type", "") or ""),
                                 index=int(index)))
    return refs


def list_parameters(doc, fixed=None):
    """Enumerate spreadsheet aliases, named sketch constraints, numeric properties."""
    fixed_keys = set(fixed or ())
    refs = []
    for obj in doc.Objects:
        type_id = getattr(obj, "TypeId", "")
        if type_id == "Spreadsheet::Sheet":
            for alias in _aliases(obj):
                refs.append(ParameterRef(str(alias), "spreadsheet", obj.Name, alias=str(alias)))
        elif type_id in SKETCH_TYPES:
            refs.extend(_sketch_refs(obj))
        if type_id == "Spreadsheet::Sheet":
            continue
        for prop in getattr(obj, "PropertiesList", []) or []:
            try:
                prop_type = obj.getTypeIdOfProperty(prop)
            except Exception:
                continue
            if str(prop).startswith("_"):
                continue
            if prop_type not in NUMERIC_PROPERTIES or prop in SKIP_PROPERTIES:
                continue
            if _is_read_only(obj, prop):
                continue
            refs.append(ParameterRef(str(prop), "property", obj.Name, property=str(prop)))
    refs.sort(key=lambda ref: (ref.object, ref.kind, ref.name, ref.index))
    return refs


def bind_parameter(doc, ref, fixed=False):
    if isinstance(ref, dict):
        ref = ParameterRef(**ref)
    if isinstance(ref, Binding):
        return Binding(ref.ref, ref.value, ref.fixed or bool(fixed))
    return Binding(ref, read_parameter(doc, ref), bool(fixed))


def _object(doc, name):
    obj = doc.getObject(name)
    if obj is None:
        raise KeyError("object not found: %s" % name)
    return obj


def _datum_value(obj, index):
    value = obj.getDatum(int(index))
    return float(getattr(value, "Value", value))


def binding_ref(binding, parameter=""):
    """Normalise a stored binding into a ParameterRef.

    Accepts constraint_index plus the legacy index/constraint keys, so studies
    written by older builds keep loading. Raises ValueError with a P010 message
    naming the parameter and the missing key instead of a bare TypeError.
    """
    if isinstance(binding, ParameterRef):
        return binding
    if isinstance(binding, Binding):
        return binding.ref
    if not isinstance(binding, dict):
        raise ValueError("P010: parameter %r has an invalid binding %r"
                         % (parameter, binding))
    kind = binding.get("kind") or ""
    label = parameter or binding.get("name") or "?"
    if kind in ("constraint", "sketch_constraint"):
        index = binding.get("constraint_index")
        if index is None:
            index = binding.get("constraint")
        if index is None:
            index = binding.get("index")
        if index is None:
            raise ValueError("P010: parameter %r binding kind 'constraint' lacks "
                             "constraint_index (keys: %s)"
                             % (label, ", ".join(sorted(binding)) or "none"))
        return ParameterRef(label, "sketch_constraint",
                            str(binding.get("sketch") or binding.get("object") or ""),
                            index=int(index))
    if kind == "spreadsheet":
        return ParameterRef(label, "spreadsheet",
                            str(binding.get("object") or ""),
                            property=str(binding.get("cell") or ""),
                            alias=str(binding.get("alias") or ""))
    if kind == "property":
        prop = binding.get("property")
        if not prop:
            raise ValueError("P010: parameter %r binding kind 'property' lacks "
                             "property (keys: %s)"
                             % (label, ", ".join(sorted(binding)) or "none"))
        return ParameterRef(label, "property", str(binding.get("object") or ""),
                            property=str(prop))
    raise ValueError("P010: parameter %r has unsupported binding kind %r"
                     % (label, kind or "missing"))


def read_parameter(doc, ref):
    if isinstance(ref, Binding):
        ref = ref.ref
    if isinstance(ref, dict):
        ref = binding_ref(ref)
    obj = _object(doc, ref.object)
    if ref.kind == "spreadsheet":
        return obj.get(ref.alias or ref.property or ref.name)
    if ref.kind == "sketch_constraint":
        return _datum_value(obj, ref.index)
    return getattr(obj, ref.property or ref.name)


def write_parameter(doc, ref, value):
    """Write a bound value; fixed bindings are left untouched and return False."""
    if isinstance(ref, Binding):
        if ref.fixed:
            return False
        ref = ref.ref
    elif isinstance(ref, dict):
        ref = binding_ref(ref)
    obj = _object(doc, ref.object)
    if ref.kind == "spreadsheet":
        text = value if isinstance(value, str) else ("%.12g" % float(value))
        obj.set(ref.alias or ref.property or ref.name, text)
    elif ref.kind == "sketch_constraint":
        obj.setDatum(int(ref.index), value)
    else:
        setattr(obj, ref.property or ref.name, value)
    return True


def write_bindings(doc, bindings):
    """Write every mutable binding; returns the number actually written."""
    written = 0
    for binding in bindings:
        if write_parameter(doc, binding, binding.value):
            written += 1
    return written


def recompute(doc):
    try:
        doc.recompute()
        return True
    except Exception:
        return False


def validate_geometry(doc, expected=None):
    expected = expected or {}
    solid_count = 0
    volumes = []
    messages = []
    boxes = []
    for obj in doc.Objects:
        shape = getattr(obj, "Shape", None)
        if shape is None:
            continue
        try:
            solids = list(shape.Solids)
        except Exception:
            solids = []
        solid_count += len(solids)
        for index, solid in enumerate(solids):
            if not solid.isValid():
                messages.append("%s solid %d is invalid" % (obj.Name, index))
            volume = float(solid.Volume)
            volumes.append(volume)
            if volume <= 0:
                messages.append("%s solid %d has non-positive volume" % (obj.Name, index))
            box = solid.BoundBox
            values = [box.XMin, box.YMin, box.ZMin, box.XMax, box.YMax, box.ZMax]
            if any(value != value or abs(value) == float("inf") for value in values):
                messages.append("%s solid %d has a non-finite bounding box" % (obj.Name, index))
            boxes.append(tuple(values))
    expected_count = expected.get("solid_count")
    if expected_count is not None and solid_count != int(expected_count):
        messages.append("expected %s solids, found %s" % (expected_count, solid_count))
    bbox = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    if boxes:
        bbox = (min(b[0] for b in boxes), min(b[1] for b in boxes), min(b[2] for b in boxes),
                max(b[3] for b in boxes), max(b[4] for b in boxes), max(b[5] for b in boxes))
    return GeometryReport(not messages, solid_count, messages, volumes, bbox)


__all__ = ["ParameterRef", "Binding", "GeometryReport", "open_base", "save_as",
           "list_parameters", "bind_parameter", "read_parameter",
           "write_parameter", "write_bindings", "recompute", "validate_geometry"]
