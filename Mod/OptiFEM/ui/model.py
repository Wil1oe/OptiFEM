"""Headless view-model for the S2 UI slice (study, parameters, parts, materials).

Load names, atomic autosave, and working-directory resolution live here too.

Pure Python: no FreeCAD and no Qt, so it is unit-testable without a display.
Panels in ui/panels.py own only widgets and call into these controllers.
"""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from ..core import document as document_mod
from ..core import materials as materials_mod
from ..core import parameters
from ..core import study as study_mod

ROLES = ("structure", "bolt", "washer", "liner", "plug", "ignored")
PRELOAD_MODES = ("all", "validation_only")
PARAMETER_TYPES = ("continuous", "integer", "discrete", "categorical", "derived")
DEFAULT_PRELOAD_N = 20200.0
DEFAULT_BASE = "model.FCStd"
PANEL_TABS = ("study", "parameters", "parts", "loads", "contacts")
LOAD_TYPES = ("force", "weight", "fixed")
LOAD_TAGS = ("service", "factored")
DOF_NAMES = ("ux", "uy", "uz", "rx", "ry", "rz")


def normalize_dof(names):
    """Validate and order DOF names; accepts ints 1..6 as well."""
    if names is None:
        return ()
    if isinstance(names, (str, int)):
        names = [names]
    ordered = []
    for name in names:
        if isinstance(name, int):
            index = name - 1
        else:
            key = str(name).strip().lower()
            if key not in DOF_NAMES:
                raise UiError("unknown DOF %r (use ux/uy/uz/rx/ry/rz)" % name)
            index = DOF_NAMES.index(key)
        if not 0 <= index < len(DOF_NAMES):
            raise UiError("unknown DOF %r (use 1..6 or ux/uy/uz/rx/ry/rz)" % name)
        if index not in ordered:
            ordered.append(index)
    return tuple(DOF_NAMES[index] for index in sorted(ordered))
from ..core.deck import GRAVITY  # noqa: E402  (shared constant, T-258)


class UiError(ValueError):
    """A rejected UI edit."""


@dataclass
class StudyState:
    name: str = "study"
    base_document: str = "model.FCStd"
    units: Dict[str, str] = field(default_factory=lambda: dict(study_mod.DEFAULT_UNITS))
    working_dir: str = "."
    seed: int = 0
    path: str = ""


def model_folder(model_path):
    """Folder containing a saved .FCStd; empty string when unsaved."""
    path = str(model_path or "").strip()
    if not path:
        return ""
    return os.path.dirname(os.path.abspath(path))


def study_path_for_model(model_path):
    folder = model_folder(model_path)
    return os.path.join(folder, "study.json") if folder else ""


class StudyController:
    def __init__(self, state: Optional[StudyState] = None):
        self.state = state or StudyState()

    def update(self, **fields):
        for key, value in fields.items():
            if not hasattr(self.state, key):
                raise UiError("unknown study field %r" % key)
            if key == "name" and not str(value).strip():
                raise UiError("study name cannot be empty")
            if key == "units":
                for unit_key, unit_value in study_mod.DEFAULT_UNITS.items():
                    if (value or {}).get(unit_key) != unit_value:
                        raise UiError("units.%s is fixed to %r" % (unit_key, unit_value))
                value = dict(study_mod.DEFAULT_UNITS)
            if key == "seed":
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise UiError("seed must be an integer")
            if key in ("base_document", "working_dir") and not str(value).strip():
                raise UiError("%s cannot be empty" % key)
            setattr(self.state, key, value)
        return self.state

    def to_study(self, parameters=None, parts=None, loads=None,
                 contacts=None) -> dict:
        data = study_mod.empty_study(self.state.name, self.state.base_document)
        data["parameters"] = list(parameters or [])
        data["parts"] = list(parts or [])
        data["loads"] = list(loads or [])
        if contacts is not None:
            data["contacts"] = contacts
        data["ui"] = {"working_dir": self.resolved_working_dir(),
                      "seed": self.state.seed}
        return data

    def resolved_working_dir(self):
        """'.' and empty resolve against the base document folder, never cwd."""
        wd = str(self.state.working_dir or "").strip()
        base = str(self.state.base_document or "").strip()
        base_dir = os.path.dirname(os.path.abspath(base)) if base else os.getcwd()
        if wd in ("", ".", "./"):
            return base_dir
        return os.path.abspath(wd)

    def save(self, path, parameters=None, parts=None, loads=None, contacts=None):
        """Merge the tab state into the study on disk and verify the write.

        T-200: the file is the base, so parameters[].value and every block the
        tab does not render survive. A mismatch rolls the file back.
        """
        from OptiFEM.core import study_save
        target = Path(path)
        result = study_save.save_merged(
            target, self.state, list(parameters or []), parts=parts,
            loads=loads, contacts=contacts)
        self.state.path = str(target)
        self.last_save = result
        return result["study"]

    def default_save_path(self, model_path=None):
        """Existing path wins; otherwise the model folder, else working dir."""
        if self.state.path:
            return self.state.path
        folder = model_folder(model_path) or self.resolved_working_dir()
        return os.path.join(folder, "study.json")

    def can_autoload(self, data, model_path):
        """Load when base is empty or matches the model filename."""
        base = str((data or {}).get("base_document") or "").strip()
        if not base:
            return True
        return os.path.basename(base) == os.path.basename(str(model_path or ""))

    def load_for_model(self, model_path, parameters=None, parts=None, loads=None,
                       contacts=None):
        """Discover study.json next to the model; never writes anything."""
        candidate = study_path_for_model(model_path)
        if not candidate or not os.path.isfile(candidate):
            return {"status": "missing", "path": candidate}
        data = study_mod.load(candidate)
        if not self.can_autoload(data, model_path):
            return {"status": "mismatch", "path": candidate}
        self.load(candidate, parameters, parts, loads, contacts)
        return {"status": "loaded", "path": candidate}

    def autosave(self, path=None, parameters=None, parts=None, loads=None,
                 contacts=None):
        """Save without raising; returns (path, error). Skips invalid states."""
        if not str(self.state.name or "").strip():
            return None, "study name is empty"
        target = str(path or self.state.path or "").strip()
        if not target:
            return None, "no study.json path yet"
        try:
            self.save(target, parameters, parts, loads, contacts)
        except Exception as exc:
            return None, str(exc)
        return target, None

    def load(self, path, parameters: "ParametersController" = None,
             parts: "PartsController" = None, loads: "LoadController" = None,
             contacts=None):
        data = study_mod.load(path)
        self.state = StudyState(
            name=data["name"],
            base_document=data["base_document"],
            units=dict(data["units"]),
            working_dir=(data.get("ui") or {}).get("working_dir", "."),
            seed=int((data.get("ui") or {}).get("seed", 0)),
            path=str(path),
        )
        if parameters is not None:
            parameters.from_study(data.get("parameters") or [])
        if parts is not None:
            parts.from_study(data.get("parts") or [])
        if parameters is not None:
            parameters._dedupe_promoted()
        if loads is not None:
            loads.from_study(data.get("loads") or [])
        if contacts is not None:
            contacts.from_study(data.get("contacts") or {})
        return self.state

    def set_working_dir(self, path):
        """Validate and store an absolute working directory."""
        import os
        text = str(path or "").strip()
        if not text:
            raise UiError("working directory cannot be empty")
        if not os.path.isdir(text):
            raise UiError("not a directory: %s" % text)
        self.state.working_dir = os.path.abspath(text)
        return self.state.working_dir

    def autofill_base(self, document_name):
        """Fill an empty/placeholder base document once; keep user values."""
        if not str(document_name or "").strip():
            return False
        current = str(self.state.base_document or "").strip()
        if current and current != DEFAULT_BASE:
            return False
        self.state.base_document = str(document_name)
        return True

    def summary(self):
        return "%s | %s | seed %d | %s" % (self.state.name, self.state.base_document,
                                           self.state.seed, self.state.working_dir)


@dataclass
class ParameterRow:
    name: str
    binding: dict
    type: str = "continuous"
    unit: str = "mm"
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = None
    values: List = field(default_factory=list)
    active: bool = True
    fixed: bool = False
    fixed_reason: str = ""
    legacy_fixed: bool = False
    group: str = ""
    source: str = "model"
    expression: str = ""
    promoted_from: tuple = None
    source_binding: dict = None
    value: object = None

    @property
    def editable(self):
        """Derived parameters are computed; everything else can be edited.

        Editing is allowed while a row is auto-fixed: adding the missing
        min/max is how the operator un-fixes it.
        """
        return self.type != "derived"

    def infer_fixed(self):
        """Derive fixed status from the parameter definition (no user toggle)."""
        reason = parameters.fixed_reason({
            "type": self.type, "min": self.min, "max": self.max,
            "step": self.step, "values": list(self.values or [])})
        if reason is None and self.legacy_fixed:
            # A study that predates T-097 may still carry fixed=true explicitly.
            reason = "explicit"
        self.fixed_reason = reason or ""
        self.fixed = bool(reason)
        return self.fixed

    def to_study(self):
        data = {"id": self.name, "label": self.name, "binding": dict(self.binding),
                "type": self.type, "unit": self.unit, "active": bool(self.active),
                "fixed": bool(self.fixed), "group": self.group}
        if self.fixed_reason:
            data["fixed_reason"] = self.fixed_reason
        if self.type == "continuous":
            data.update({"min": self.min, "max": self.max, "step": self.step})
        elif self.type in ("discrete", "categorical"):
            data["values"] = list(self.values)
        elif self.type == "integer":
            data.update({"min": self.min, "max": self.max})
        elif self.type == "derived":
            data["expression"] = self.expression
        if self.value is not None and not (isinstance(self.value, str)
                                          and not self.value.strip()):
            data["value"] = self.value
        return data


def parameter_ref(binding):
    """Convert a stored binding dict into a core ParameterRef."""
    kind = (binding or {}).get("kind")
    if kind == "spreadsheet":
        alias = binding.get("alias") or ""
        return document_mod.ParameterRef(alias or binding.get("cell", ""), "spreadsheet",
                                         binding.get("object", ""), alias=alias)
    if kind == "constraint":
        return document_mod.ParameterRef("constraint", "sketch_constraint",
                                         binding.get("sketch", ""),
                                         index=int(binding.get("constraint_index", 0)))
    if kind == "property":
        prop = binding.get("property", "")
        return document_mod.ParameterRef(prop, "property", binding.get("object", ""),
                                         property=prop)
    raise UiError("binding %r cannot be written" % kind)


class ParametersController:
    def __init__(self, doc=None):
        self.doc = doc
        self.rows: List[ParameterRow] = []
        self.revision = 0
        # Names the operator deleted; discovery must never re-add them.
        self.removed = set()

    def _touch(self):
        self.revision += 1
        return self.revision

    @staticmethod
    def unique_name(row, used):
        """Deterministic unique id: 'Length' -> 'Pad.Length' -> 'Pad.Length#2'.

        The suffix comes from the binding object, so the same study always
        migrates to the same ids (stable across reloads and machines).
        """
        name = (row.name or "").strip() or "parameter"
        if name not in used:
            return name
        binding = row.binding or {}
        owner = (binding.get("object") or binding.get("sketch") or
                 getattr(row, "group", "") or "").strip()
        candidate = name
        if owner and not name.startswith(owner + "."):
            candidate = "%s.%s" % (owner, name)
        if candidate not in used:
            return candidate
        index = 2
        while "%s#%d" % (candidate, index) in used:
            index += 1
        return "%s#%d" % (candidate, index)

    @staticmethod
    def _binding_key(binding):
        kind = binding.get("kind")
        if kind == "spreadsheet":
            return ("spreadsheet", binding.get("object"), binding.get("alias")
                    or binding.get("cell"))
        if kind == "constraint":
            return ("constraint", binding.get("sketch"), binding.get("constraint_index"))
        if kind == "property":
            return ("property", binding.get("object"), binding.get("property"))
        return ("derived", binding.get("kind"))

    def refresh(self, doc=None):
        """Merge discovered document parameters, keeping edits and study flags."""
        if doc is not None:
            self.doc = doc
        if self.doc is None:
            # Study-loaded rows are the only source when no document is open.
            return self.rows
        refs = document_mod.list_parameters(self.doc)
        promoted_rows = [row for row in self.rows
                         if getattr(row, "promoted_from", None)]
        promoted_keys = set()
        for row in promoted_rows:
            promoted_keys.add(row.promoted_from)
            promoted_keys.add(self._binding_key(row.binding))
        existing = {}
        derived = []
        for row in self.rows:
            if row in promoted_rows:
                continue
            if row.source == "derived" or row.binding.get("kind") == "derived":
                derived.append(row)
            else:
                existing[self._binding_key(row.binding)] = row
        merged = []
        for ref in refs:
            row = self._row_from_ref(ref)
            key = self._binding_key(row.binding)
            if key in promoted_keys:
                continue
            previous = existing.pop(key, None)
            if previous is not None:
                if previous.name in self.removed:
                    continue
                for field in ("type", "unit", "min", "max", "step", "values",
                              "active", "fixed_reason", "group", "expression"):
                    setattr(row, field, getattr(previous, field))
            if row.name in self.removed:
                continue
            used = {item.name for item in merged}
            row.name = self.unique_name(row, used)
            row.infer_fixed()
            merged.append(row)
        self.rows = merged + promoted_rows + derived
        return self._touch() and self.rows

    def _binding(self, ref):
        if ref.kind == "spreadsheet":
            return {"kind": "spreadsheet", "object": ref.object,
                    "cell": self._alias_cell(ref.object, ref.alias), "alias": ref.alias}
        if ref.kind == "sketch_constraint":
            return {"kind": "constraint", "sketch": ref.object,
                    "constraint_index": ref.index}
        return {"kind": "property", "object": ref.object, "property": ref.property}

    def _alias_cell(self, object_name, alias):
        """Resolve an alias to its cell (Params.B1) for the mini spreadsheet."""
        if not alias:
            return ""
        try:
            obj = self.doc.getObject(object_name)
            cell = obj.getCellFromAlias(alias)
        except Exception:
            return ""
        return str(cell or "")

    def _row_from_ref(self, ref):
        row = ParameterRow(name=ref.name, binding=self._binding(ref),
                           group=ref.object, source="model")
        row.value = self._read(ref)
        return row

    def _read(self, ref):
        try:
            return document_mod.read_parameter(self.doc, ref)
        except Exception:
            return None

    def add_from_model(self, ref=None, name=None, **overrides):
        """Add a picker selection (ParameterRef or dict) or a duplicate by name."""
        if ref is None:
            if name is None:
                raise UiError("add_from_model needs a reference or a name")
            existing = self.get(name)
            if existing is None:
                raise UiError("unknown parameter %r" % name)
            row = ParameterRow(name=existing.name, binding=dict(existing.binding),
                               source=existing.source)
        elif isinstance(ref, dict):
            row = ParameterRow(name=ref.get("name") or ref.get("key", ""),
                               binding=dict(ref.get("binding") or {}),
                               source=ref.get("source", "model"))
        else:
            row = self._row_from_ref(ref)
        for key, value in overrides.items():
            if not hasattr(row, key):
                raise UiError("unknown parameter field %r" % key)
            setattr(row, key, value)
        if not row.name:
            raise UiError("parameter needs a name")
        if any(existing.binding == row.binding for existing in self.rows):
            raise UiError("parameter %r is already in the table" % row.name)
        self.rows.append(row)
        return row

    def add_derived(self, name, expression, unit="", group="derived"):
        if not str(expression).strip():
            raise UiError("derived parameter %r needs an expression" % name)
        row = ParameterRow(name=name, binding={"kind": "derived"}, type="derived",
                           expression=str(expression), unit=unit, group=group,
                           source="derived")
        self.rows.append(row)
        return row

    def get(self, name):
        for row in self.rows:
            if row.name == name:
                return row
        return None

    def edit(self, name, **fields):
        row = self.get(name)
        if row is None:
            raise UiError("unknown parameter %r" % name)
        for key, value in fields.items():
            if key == "type":
                row.type = value
                self._apply_type_defaults(row)
                continue
            if not hasattr(row, key):
                raise UiError("unknown parameter field %r" % key)
            if key in ("name", "binding", "fixed", "source"):
                raise UiError("parameter field %r is not editable" % key)
            if key == "type" and value not in PARAMETER_TYPES:
                raise UiError("unknown parameter type %r" % value)
            setattr(row, key, value)
        row.infer_fixed()
        return row

    @staticmethod
    def _apply_type_defaults(row):
        """Fill blank fields for the new type; never overwrite existing values."""
        if row.type == "continuous":
            if row.min is None:
                row.min = 0.0
            if row.max is None:
                row.max = 1.0
            if row.step is None:
                row.step = 0.1
        elif row.type == "discrete":
            if not row.values:
                row.values = [0, 1, 2]
        elif row.type == "integer":
            if row.min is None:
                row.min = 0
            if row.max is None:
                row.max = 1

    def _sheet(self, name):
        sheets = [obj for obj in self.doc.Objects
                  if getattr(obj, "TypeId", "") == "Spreadsheet::Sheet"]
        for sheet in sheets:
            if sheet.Name == name:
                return sheet
        if sheets:
            return sheets[0]
        sheet = self.doc.addObject("Spreadsheet::Sheet", name)
        self.doc.recompute()
        return sheet

    def _aliases(self, sheet):
        try:
            return [str(alias) for alias in sheet.getAliases()]
        except Exception:
            pass
        aliases = []
        try:
            cells = list(sheet.getUsedCells())
        except Exception:
            cells = []
        for cell in cells:
            try:
                alias = sheet.getAlias(str(cell))
            except Exception:
                alias = None
            if alias:
                aliases.append(str(alias))
        return aliases

    def _unique_alias(self, sheet, wanted):
        base = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in wanted) or "param"
        if not (base[0].isalpha() or base[0] == "_"):
            base = "p_" + base
        existing = set(self._aliases(sheet))
        alias = base
        index = 2
        while alias in existing:
            alias = "%s_%d" % (base, index)
            index += 1
        return alias

    def promote_to_spreadsheet(self, name, sheet_name="Parameters"):
        """Move a property/constraint parameter into a spreadsheet cell + alias."""
        row = self.get(name)
        if row is None:
            raise UiError("unknown parameter %r" % name)
        if row.binding.get("kind") == "spreadsheet":
            raise UiError("parameter %r is already bound to a spreadsheet" % name)
        if row.source == "derived" or row.binding.get("kind") == "derived":
            raise UiError("derived parameter %r cannot be moved" % name)
        if self.doc is None:
            raise UiError("no document is bound")
        value = row.value
        if value is None:
            value = document_mod.read_parameter(self.doc, parameter_ref(row.binding))
        sheet = self._sheet(sheet_name)
        alias = self._unique_alias(sheet, row.name)
        used = self._alias_cells(sheet)
        cell = "B%d" % (len(used) + 1)
        try:
            sheet.set(cell, "%.12g" % float(value))
            sheet.setAlias(cell, alias)
        except Exception as exc:
            raise UiError("cannot write %s.%s: %s" % (sheet.Name, cell, exc))
        source_binding = dict(row.binding)
        expr = "%s.%s" % (sheet.Name, alias)
        try:
            self._bind_expression(self.doc, row, source_binding, expr)
        except Exception as exc:
            raise UiError("cannot bind %s to the spreadsheet: %s" % (name, exc))
        row.binding = {"kind": "spreadsheet", "object": sheet.Name, "cell": cell,
                       "alias": alias}
        row.source_binding = source_binding
        row.promoted_from = self._binding_key(source_binding)
        row.value = value
        self.doc.recompute()
        self._touch()
        return row

    @staticmethod
    def _bind_expression(doc, row, binding, expression):
        """Link the original property/constraint to the spreadsheet cell."""
        if binding.get("kind") == "property":
            obj = doc.getObject(binding.get("object"))
            if obj is None:
                raise UiError("object %r not found" % binding.get("object"))
            obj.setExpression(binding.get("property"), expression)
        elif binding.get("kind") == "constraint":
            sketch = doc.getObject(binding.get("sketch"))
            if sketch is None:
                raise UiError("sketch %r not found" % binding.get("sketch"))
            index = int(binding.get("constraint_index", 0))
            sketch.setExpression("Constraints[%d]" % index, expression)
        else:
            raise UiError("binding %r cannot be linked" % binding.get("kind"))

    def _alias_cells(self, sheet):
        try:
            return list(sheet.getUsedCells())
        except Exception:
            return []

    def set_active(self, name, active):
        """Toggle active independently of fixed (no value edit, no fixed guard)."""
        row = self.get(name)
        if row is None:
            raise UiError("unknown parameter %r" % name)
        row.active = bool(active)
        return row

    def set_value(self, name, value):
        """Write a value back through the model binding."""
        row = self.get(name)
        if row is None:
            raise UiError("unknown parameter %r" % name)
        if row.source == "derived" or row.binding.get("kind") == "derived":
            raise UiError("derived parameter %r is computed" % name)
        if self.doc is None:
            raise UiError("no document is bound")
        document_mod.write_parameter(self.doc, parameter_ref(row.binding), value)
        document_mod.recompute(self.doc)
        if row.source_binding:
            try:
                row.value = document_mod.read_parameter(
                    self.doc, parameter_ref(row.source_binding))
            except Exception:
                row.value = value
        else:
            row.value = value
        self._touch()
        return row

    def remove(self, name):
        row = self.get(name)
        if row is None:
            raise UiError("unknown parameter %r" % name)
        self.rows.remove(row)
        self.removed.add(name)
        return row

    def restore(self, name):
        """Undo a deletion (explicit re-add)."""
        self.removed.discard(name)

    def from_study(self, parameters):
        self.rows = []
        for item in parameters:
            binding = dict(item.get("binding") or {})
            if binding.get("kind") in ("constraint", "sketch_constraint"):
                # Canonical key is constraint_index; accept the legacy spellings.
                index = binding.get("constraint_index")
                if index is None:
                    index = binding.get("constraint", binding.get("index"))
                binding = {"kind": "constraint",
                           "sketch": binding.get("sketch") or binding.get("object") or "",
                           "constraint_index": index}
            row = ParameterRow(
                name=item.get("id") or item.get("name") or "",
                binding=binding,
                type=item.get("type", "continuous"),
                unit=item.get("unit", ""),
                min=item.get("min"), max=item.get("max"), step=item.get("step"),
                values=list(item.get("values") or []),
                active=bool(item.get("active", True)),
                fixed=bool(item.get("fixed", False)),
                fixed_reason=str(item.get("fixed_reason") or ""),
                legacy_fixed=bool(item.get("fixed", False))
                             and item.get("fixed_reason") in (None, "", "explicit"),
                group=item.get("group", ""),
                source="derived" if item.get("type") == "derived" else "model",
                expression=item.get("expression", ""),
            )
            row.infer_fixed()
            row.name = self.unique_name(row, {item.name for item in self.rows})
            self.rows.append(row)
        self._touch()
        return self.rows

    def to_study(self):
        self._dedupe_promoted()
        return [row.to_study() for row in self.rows]

    def _dedupe_promoted(self):
        """Collapse a promoted row and its leftover source row into one."""
        by_name = {}
        for row in list(self.rows):
            by_name.setdefault(row.name, []).append(row)
        for name, rows in by_name.items():
            if len(rows) < 2:
                continue
            sheets = [row for row in rows if row.binding.get("kind") == "spreadsheet"]
            if not sheets:
                continue
            keep = sheets[0]
            for row in rows:
                if row is keep:
                    continue
                if keep.source_binding is None:
                    keep.source_binding = dict(row.binding)
                    keep.promoted_from = self._binding_key(row.binding)
                self.rows.remove(row)
        return self.rows

    @staticmethod
    def _step_values(row):
        """Show the value control that matches the row type."""
        if row.type in ("discrete", "categorical"):
            values = ", ".join(str(value) for value in row.values)
            return values or "(no values yet)"
        if row.type == "integer":
            if row.min is None and row.max is None:
                return "(no bounds yet)"
            return "%s..%s" % ("" if row.min is None else row.min,
                               "" if row.max is None else row.max)
        if row.type == "derived":
            return row.expression or "(no expression yet)"
        if row.step is None:
            return ""
        return row.step

    def expression_names(self):
        """Parameter names offered as autocomplete suggestions."""
        return [row.name for row in self.rows if row.name]

    def _source_label(self, row):
        binding = row.binding or {}
        if binding.get("kind") == "spreadsheet":
            cell = binding.get("cell") or ""
            where = "%s.%s" % (binding.get("object", ""), cell) if cell else binding.get("object", "")
            return "spreadsheet %s" % where
        if binding.get("kind") == "constraint":
            return "sketch constraint %s[%s]" % (binding.get("sketch", ""),
                                                 binding.get("constraint_index", ""))
        if binding.get("kind") == "property":
            return "property %s.%s" % (binding.get("object", ""),
                                       binding.get("property", ""))
        return "derived"

    def expression_catalog(self):
        """Autocomplete entries with a human source; duplicates stay distinguishable."""
        return [{"name": row.name,
                 "source": self._source_label(row),
                 "label": "%s — %s" % (row.name, self._source_label(row))}
                for row in self.rows if row.name]

    def column_width_hints(self, padding=24, per_char=8, cap=260):
        """Pixel width per table column from the widest header or cell."""
        headers = ("Name", "Binding", "Type", "Min", "Max", "Step/Values", "Unit",
                   "Active", "Group", "Value")
        cells = [["%s" % row["name"], "%s" % row["binding"],
                  self._type_label(row),
                  "%s" % ("" if row["min"] is None else row["min"]),
                  "%s" % ("" if row["max"] is None else row["max"]),
                  "%s" % ("" if row["step"] is None else row["step"]),
                  "%s" % row["unit"], "Active", "%s" % row["group"],
                  "%s" % ("" if row["value"] is None else row["value"])]
                 for row in self.table()]
        widths = []
        for index, header in enumerate(headers):
            longest = len(header)
            for row in cells:
                longest = max(longest, len(row[index]))
            widths.append(min(cap, longest * per_char + padding))
        return widths

    def table(self):
        return [{"name": row.name,
                 "binding": self._binding_label(row),
                 "type": row.type,
                 "min": row.min, "max": row.max,
                 "step": self._step_values(row), "values": list(row.values),
                 "unit": row.unit,
                 "active": row.active, "fixed": row.fixed,
                 "fixed_reason": row.fixed_reason,
                 "group": row.group, "editable": row.editable,
                 "value": row.value}
                for row in self.rows]

    @staticmethod
    def _type_label(row):
        """Type cell text; auto-fixed rows carry a compact [fixed] badge."""
        if row.get("fixed") and row.get("fixed_reason"):
            return "%s [fixed: %s]" % (row["type"], row["fixed_reason"])
        return "%s" % row["type"]

    @staticmethod
    def _binding_label(row):
        binding = row.binding
        if binding.get("kind") == "spreadsheet":
            return "spreadsheet: %s.%s" % (binding.get("object", ""),
                                           binding.get("alias") or binding.get("cell", ""))
        if binding.get("kind") == "constraint":
            return "constraint: %s[%s]" % (binding.get("sketch", ""),
                                           binding.get("constraint_index", ""))
        if binding.get("kind") == "property":
            return "property: %s.%s" % (binding.get("object", ""),
                                        binding.get("property", ""))
        return str(binding.get("kind", ""))


@dataclass
class PartRow:
    name: str
    role: str = "structure"
    material: Optional[str] = None
    friction: Optional[float] = None
    axis: str = "global"
    preload_mode: Optional[str] = None
    preload_N: Optional[float] = None

    @property
    def shows_preload(self):
        return self.role == "bolt"

    def to_study(self):
        data = {"name": self.name, "role": self.role, "material": self.material,
                "material_axis": {"kind": self.axis}}
        if self.role == "bolt":
            data["preload_mode"] = self.preload_mode
            data["preload_N"] = self.preload_N
        return data


class PartsController:
    def __init__(self, materials: "MaterialsController" = None):
        self.materials = materials
        self.rows: Dict[str, PartRow] = {}

    @staticmethod
    def _name_of(item):
        """Accept PartRef, dict, or a plain name without hashing the object."""
        if isinstance(item, str):
            return item
        if isinstance(item, dict):
            name = item.get("name") or item.get("id")
        else:
            name = getattr(item, "name", None) or getattr(item, "Name", None)
            if name is None and hasattr(item, "object"):
                name = getattr(item.object, "Name", None)
        if not name:
            raise UiError("solid reference %r has no name" % (item,))
        return str(name)

    def sync_solids(self, solids):
        names = [self._name_of(item) for item in solids]
        self.rows = {name: self.rows.get(name, PartRow(name=name)) for name in names}
        return list(self.rows.values())

    def get(self, name):
        row = self.rows.get(name)
        if row is None:
            raise UiError("unknown part %r" % name)
        return row

    def column_width_hints(self, padding=24, per_char=8, cap=260):
        headers = ("Part", "Role", "Material", "Friction", "Axis",
                   "Preload mode", "Preload N")
        widths = []
        for index, header in enumerate(headers):
            longest = len(header)
            for row in self.rows.values():
                values = (row.name, row.role, row.material or "",
                          "" if row.friction is None else str(row.friction),
                          row.axis, row.preload_mode or "",
                          "" if row.preload_N is None else str(row.preload_N))
                longest = max(longest, len(values[index]))
            widths.append(min(cap, longest * per_char + padding))
        return widths

    @staticmethod
    def role_options():
        return list(ROLES)

    def preload_visible(self, name):
        return self.get(name).role == "bolt"

    def set_role(self, name, role):
        if role not in ROLES:
            raise UiError("unknown role %r" % role)
        row = self.get(name)
        row.role = role
        if role == "bolt":
            row.preload_mode = row.preload_mode or PRELOAD_MODES[0]
            row.preload_N = DEFAULT_PRELOAD_N if row.preload_N is None else row.preload_N
        else:
            row.preload_mode = None
            row.preload_N = None
        return row

    def set_material(self, name, material):
        row = self.get(name)
        if material is None:
            row.material = None
            row.friction = None
            return row
        if self.materials is None:
            raise UiError("no material table is loaded")
        data = self.materials.get(material)
        if data is None:
            raise UiError("unknown material %r" % material)
        row.material = material
        row.friction = data.get("friction")
        if data.get("model") == "orthotropic":
            row.axis = row.axis or "global"
        return row

    def set_axis(self, name, axis):
        row = self.get(name)
        if axis not in materials_mod.AXES:
            raise UiError("unknown material axis %r" % axis)
        data = self.materials.get(row.material) if self.materials and row.material else None
        if not data or data.get("model") != "orthotropic":
            raise UiError("axis applies only to orthotropic parts")
        row.axis = axis
        return row

    def set_preload(self, name, mode=None, value=None):
        row = self.get(name)
        if row.role != "bolt":
            raise UiError("preload applies only to bolt parts")
        if mode is not None:
            if mode not in PRELOAD_MODES:
                raise UiError("unknown preload mode %r" % mode)
            row.preload_mode = mode
        if value is not None:
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise UiError("preload must be a number")
            if value <= 0:
                raise UiError("preload must be > 0")
            row.preload_N = value
        return row

    def from_study(self, parts):
        self.rows = {}
        for item in parts:
            row = PartRow(name=item["name"], role=item.get("role", "structure"),
                          material=item.get("material"),
                          axis=(item.get("material_axis") or {}).get("kind", "global"),
                          preload_mode=item.get("preload_mode"),
                          preload_N=item.get("preload_N"))
            if row.material and self.materials:
                data = self.materials.get(row.material)
                row.friction = (data or {}).get("friction")
            self.rows[row.name] = row
        return list(self.rows.values())

    def to_study(self):
        return [row.to_study() for row in self.rows.values()]


@dataclass
class LoadRow:
    case_id: str
    name: str = ""
    type: str = "force"
    part: str = ""
    sub: str = ""
    sub_kind: str = "face"
    surface: str = ""
    magnitude: float = 0.0
    direction: tuple = (0.0, 0.0, -1.0)
    edge: str = ""
    moment: Optional[float] = None
    tag: str = "service"
    dof: tuple = ()
    value: float = 0.0

    @property
    def unit(self):
        if self.type == "fixed":
            return ""
        return "N" if self.type == "force" else "kg"

    @property
    def force_N(self):
        return self.magnitude if self.type == "force" else self.magnitude * GRAVITY

    @property
    def reference(self):
        """Stable subshape reference: Part + element name (Face3, Vertex5)."""
        reference = {"part": self.part, "sub": self.sub, "kind": self.sub_kind}
        if self.surface:
            reference["surface"] = self.surface
        return reference

    def to_study(self):
        data = {"id": self.case_id, "name": self.name or self.case_id,
                "type": self.type, "target": self.reference,
                "magnitude": self.magnitude, "unit": self.unit,
                "direction": list(self.direction), "edge": self.edge,
                "moment": self.moment, "tag": self.tag}
        if self.type == "fixed":
            data["dof"] = list(self.dof)
            data["value"] = float(self.value)
        return data


class LoadController:
    """Force and weight load cases with stable face/point references."""

    def __init__(self):
        self.rows: List[LoadRow] = []
        self.revision = 0

    def _touch(self):
        self.revision += 1
        return self.revision

    def get(self, case_id):
        for row in self.rows:
            if row.case_id == case_id:
                return row
        return None

    def add(self, case_id=None, type="force", part="", sub="", sub_kind="face",
            magnitude=0.0, direction=(0.0, 0.0, -1.0), edge="", moment=None,
            tag="service", name="", dof=None, value=0.0, surface=""):
        if type not in LOAD_TYPES:
            raise UiError("unknown load type %r" % type)
        if tag not in LOAD_TAGS:
            raise UiError("load tag must be service or factored")
        if not part:
            raise UiError("load target needs a part")
        if type == "force" and not sub:
            raise UiError("force loads need a picked face or point")
        if type == "fixed":
            if not sub:
                raise UiError("a fixed condition needs a picked face or point")
            dof = normalize_dof(dof)
            if not dof:
                raise UiError("select at least one DOF (ux/uy/uz/rx/ry/rz)")
        if edge and direction and tuple(direction) != (0.0, 0.0, -1.0):
            raise UiError("use either a direction vector or a picked edge, not both")
        try:
            magnitude = float(magnitude)
        except (TypeError, ValueError):
            raise UiError("magnitude must be a number")
        if type != "fixed" and magnitude <= 0:
            raise UiError("magnitude must be greater than zero")
        case_id = case_id or self.next_id()
        if self.get(case_id):
            raise UiError("load case %r already exists" % case_id)
        row = LoadRow(case_id=case_id, name=name or case_id, type=type, part=part, sub=sub,
                      sub_kind=sub_kind or "face", surface=str(surface or ""),
                      magnitude=magnitude,
                      direction=tuple(direction or (0.0, 0.0, -1.0)), edge=edge,
                      moment=moment, tag=tag,
                      dof=tuple(normalize_dof(dof)) if type == "fixed" else (),
                      value=float(value if type == "fixed" else 0.0))
        self.rows.append(row)
        self._touch()
        return row

    def next_id(self):
        index = len(self.rows) + 1
        while self.get("LC%d" % index):
            index += 1
        return "LC%d" % index

    def update(self, case_id, **fields):
        row = self.get(case_id)
        if row is None:
            raise UiError("unknown load case %r" % case_id)
        if "type" in fields and fields["type"] not in LOAD_TYPES:
            raise UiError("unknown load type %r" % fields["type"])
        if "tag" in fields and fields["tag"] not in LOAD_TAGS:
            raise UiError("load tag must be service or factored")
        if "dof" in fields:
            fields["dof"] = normalize_dof(fields["dof"])
            if not fields["dof"]:
                raise UiError("select at least one DOF (ux/uy/uz/rx/ry/rz)")
        if "type" in fields and fields["type"] == "fixed":
            if not fields.get("dof", row.dof):
                raise UiError("a fixed condition needs at least one DOF")
        for key, value in fields.items():
            if not hasattr(row, key):
                raise UiError("unknown load field %r" % key)
            setattr(row, key, value)
        self._touch()
        return row

    def remove(self, case_id):
        row = self.get(case_id)
        if row is None:
            raise UiError("unknown load case %r" % case_id)
        self.rows.remove(row)
        self._touch()

    def from_study(self, loads):
        self.rows = []
        for item in loads or []:
            target = item.get("target") or {}
            case_id = item.get("id") or self.next_id()
            row = LoadRow(case_id=case_id,
                          name=item.get("name") or case_id,
                          type=item.get("type", "force"),
                          part=target.get("part", ""), sub=target.get("sub", ""),
                          sub_kind=target.get("kind", "face"),
                          surface=str(target.get("surface") or ""),
                          magnitude=float(item.get("magnitude", 0.0)),
                          direction=tuple(item.get("direction") or (0.0, 0.0, -1.0)),
                          edge=item.get("edge", ""), moment=item.get("moment"),
                          tag=item.get("tag", "service"),
                          dof=normalize_dof(item.get("dof")),
                          value=float(item.get("value", 0.0) or 0.0))
            self.rows.append(row)
        self._touch()
        return self.rows

    def to_study(self):
        return [row.to_study() for row in self.rows]

    def table(self):
        rows = []
        for row in self.rows:
            if row.type == "fixed":
                rows.append({"id": row.case_id, "name": row.name or row.case_id,
                             "type": row.type, "part": row.part, "sub": row.sub,
                             "surface": row.surface,
                             "target": row.sub or "(whole part)",
                             "magnitude": row.value, "unit": "",
                             "direction": ",".join(row.dof),
                             "moment": row.moment, "tag": row.tag})
            else:
                rows.append({"id": row.case_id, "name": row.name or row.case_id,
                             "type": row.type, "part": row.part, "sub": row.sub,
                             "surface": row.surface,
                             "target": row.sub or "(whole part)",
                             "magnitude": row.magnitude, "unit": row.unit,
                             "direction": row.edge or
                             "(%g, %g, %g)" % tuple(row.direction),
                             "moment": row.moment, "tag": row.tag})
        return rows

    @staticmethod
    def parse_reference(text):
        part, _, sub = str(text).rpartition(".")
        if not part or not sub:
            raise UiError("reference must look like Part.Face3")
        kind = "point" if sub.startswith("Vertex") else "face"
        return part, sub, kind

    @staticmethod
    def format_reference(part, sub):
        return "%s.%s" % (part, sub)

    @staticmethod
    def resolve_part_name(doc, name):
        """Map a PartDesign feature to its final Body; keep primitives as-is."""
        if doc is None or not name:
            return name
        try:
            obj = doc.getObject(name)
        except Exception:
            return name
        if obj is None:
            return name
        if getattr(obj, "TypeId", "") == "PartDesign::Body":
            return obj.Name
        if str(getattr(obj, "TypeId", "")).startswith("PartDesign::"):
            for candidate in doc.Objects:
                if getattr(candidate, "TypeId", "") != "PartDesign::Body":
                    continue
                members = [getattr(m, "Name", m) for m in
                           (getattr(candidate, "Group", None) or [])]
                tip = getattr(candidate, "Tip", None)
                if tip is not None:
                    members.append(getattr(tip, "Name", tip))
                if obj.Name in members:
                    return candidate.Name
        return name

    def normalize_parts(self, doc):
        """Point existing load cases at final solids (Pad -> Body)."""
        if doc is None:
            return self.rows
        for row in self.rows:
            row.part = self.resolve_part_name(doc, row.part)
        return self.rows

    @staticmethod
    def resolve(doc, row):
        """Resolve a stored reference after recompute; None if it drifted."""
        try:
            obj = doc.getObject(row.part)
            shape = getattr(obj, "Shape", None)
            return shape.getElement(row.sub) if shape is not None else None
        except Exception:
            return None


class MaterialsController:
    def __init__(self):
        self.rows = []
        self.source = ""

    def assign(self, parts, part, material, axis=None):
        """Assign a material to a part; the axis is used only when orthotropic."""
        row = parts.set_material(part, material)
        if material:
            data = self.get(material) or {}
            if data.get("model") == "orthotropic":
                parts.set_axis(part, axis or row.axis or "global")
        return row

    def import_csv(self, path, axis="global"):
        self.rows = materials_mod.import_csv(path, axis=axis)
        self.source = str(path)
        return self.rows

    def get(self, name):
        for row in self.rows:
            if row["name"] == name:
                return row
        return None

    def names(self):
        return [row["name"] for row in self.rows]

    def preview(self):
        columns = ["name", "model", "density", "friction", "tensile", "compressive"]
        table = []
        for row in self.rows:
            entry = {key: row.get(key) for key in columns}
            entry["E"] = row.get("E", row.get("E1"))
            entry["axis"] = row.get("axis", "global")
            table.append(entry)
        return table


__all__ = ["UiError", "ROLES", "PRELOAD_MODES", "PARAMETER_TYPES",
           "StudyState", "StudyController", "ParameterRow", "ParametersController",
           "PartRow", "PartsController", "MaterialsController"]
