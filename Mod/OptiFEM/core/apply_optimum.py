"""T-192: apply an optimization's chosen values to the study, safely.

Headless and FreeCAD-free: preview, guards, atomic write, timestamped backups,
restore, and staleness all live here so the dialog only renders rows.
"""

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

try:
    from . import geometry_check, mesh_settings
except ImportError:  # pragma: no cover - direct script import
    import geometry_check
    import mesh_settings

SCHEMA = "optifem/apply/v1"
MARKER = "applied_optimum.json"
BACKUP_PREFIX = "study-"
MAX_BACKUPS = 10


class ApplyError(ValueError):
    """The optimum cannot be applied; the message says exactly why."""


class ApplyBlocked(ApplyError):
    """Guard refusal with structured details and an override option."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = list(details or [])

    @property
    def overridable(self):
        return bool(self.details) and all(
            item.get("overridable") for item in self.details)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApplyError("cannot read %s: %s" % (path, exc))


def optimization_path(workdir):
    return Path(workdir) / "optimization.json"


def chosen_values(optimization):
    chosen = (optimization or {}).get("chosen") or {}
    values = chosen.get("values")
    if not isinstance(values, dict) or not values:
        values = chosen.get("parameters")
    if not isinstance(values, dict) or not values:
        raise ApplyError("optimization has no chosen parameter values")
    return dict(values)


def parameter_table(study):
    """(index, positions, duplicates, invalid) for study['parameters']."""
    index, positions, duplicates, invalid = {}, {}, [], []
    for position, item in enumerate((study or {}).get("parameters") or []):
        if not isinstance(item, dict):
            invalid.append(position)
            continue
        key = item.get("id") or item.get("name")
        if not key:
            continue
        key = str(key)
        if key in index:
            duplicates.append(key)
        index[key] = item
        positions[key] = position
    return index, positions, duplicates, invalid


def parameter_index(study):
    return parameter_table(study)[0]


def collect_warnings(study, rows):
    """Non-blocking warnings: inactive rows and malformed parameter entries."""
    warnings = []
    _index, _positions, _duplicates, invalid = parameter_table(study)
    for position in invalid:
        warnings.append("parameters[%d] is not an object; skipped" % position)
    for row in rows:
        if row.get("selected", True) and row.get("active") is False:
            warnings.append("%s is inactive; applying it anyway"
                            % row.get("parameter"))
    return warnings


def resolve_path(study, path):
    """(found, value) for a dotted path; a direct dotted key also works."""
    if isinstance(study, dict) and path in study:
        return True, study[path]
    node = study
    for part in str(path).split("."):
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def set_path(study, path, value, row=None):
    if row and (row.get("kind") == "parameter"
                or str(path) in parameter_index(study)):
        index, positions, _duplicates, _invalid = parameter_table(study)
        position = row.get("index") if row and row.get("index") is not None \
            else positions.get(str(path))
        if position is None or position >= len(study.get("parameters") or []):
            raise ApplyError("unknown parameter: %s" % path)
        study["parameters"][position]["value"] = value
        return
    if path in study:
        study[path] = value
        return
    parts = str(path).split(".")
    node = study
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            raise ApplyError("unknown parameter path: %s" % path)
        node = child
    if parts[-1] not in node:
        raise ApplyError("unknown parameter path: %s" % path)
    node[parts[-1]] = value


def _unit(study, parameter):
    unit = (parameter or {}).get("unit")
    if unit:
        return str(unit)
    return ""


def _delta(current, optimum):
    try:
        return float(optimum) - float(current)
    except (TypeError, ValueError):
        return None


def preview(study, optimization, selected=None):
    """Rows: parameter, current, optimum, delta, unit, selected.

    Without an explicit selection, variable and path rows are selected and
    fixed rows are not (T-218); validate_rows refuses a ticked fixed row.
    """
    values = chosen_values(optimization)
    index, positions, _duplicates, _invalid = parameter_table(study)
    rows = []
    for name in values:
        key = str(name)
        parameter = index.get(key)
        if parameter is not None:
            position = positions[key]
            unset = "value" not in parameter
            current = parameter.get("value")
            fixed = bool(parameter.get("fixed"))
            row = {
                "parameter": key,
                "current": current,
                "unset": bool(unset),
                "optimum": values[name],
                "delta": _delta(current, values[name]) if not unset else None,
                "unit": _unit(study, parameter),
                # T-218: fixed parameters are shown but unticked by default;
                # an explicit selection still wins.
                "selected": (not fixed) if selected is None
                else key in selected,
                "known": True,
                "kind": "parameter",
                "index": position,
                "fixed": fixed,
                "enabled": not fixed,
                "reason": "fixed" if fixed else None,
                "active": parameter.get("active", True) is not False,
            }
        else:
            found, current = resolve_path(study, key)
            row = {
                "parameter": key,
                "current": current if found else None,
                "unset": not found,
                "optimum": values[name],
                "delta": _delta(current, values[name]) if found else None,
                "unit": "",
                "selected": True if selected is None else key in selected,
                "known": found,
                "kind": "path",
                "index": None,
                "fixed": False,
                "enabled": True,
                "reason": None,
                "active": True,
            }
        rows.append(row)
    return rows


def validate_rows(study, rows, schema=None):
    """Problems that block Apply; each names the parameter exactly."""
    problems = []
    if schema is not None and study.get("schema") != schema:
        problems.append("study schema %r is not %r"
                        % (study.get("schema"), schema))
    try:
        from OptiFEM.core import study as study_mod
        for item in study_mod.validate(study):
            # Malformed parameter entries are a warning, not a traceback.
            if item.startswith("parameters[") and item.endswith(
                    "must be an object"):
                continue
            problems.append("study: " + item)
    except Exception:
        pass
    index, _positions, duplicates, _invalid = parameter_table(study)
    known = ", ".join(sorted(index)) or "(none)"
    for duplicate in sorted(set(duplicates)):
        problems.append("duplicate parameter id: %s" % duplicate)
    for row in rows:
        if not row.get("selected", True):
            continue
        name = str(row.get("parameter"))
        kind = row.get("kind")
        if kind is None:
            kind = "parameter" if name in index else "path"
        parameter = index.get(name) if kind == "parameter" else None
        if kind == "parameter":
            if parameter is None:
                problems.append("unknown parameter: %s; known ids: %s"
                                % (name, known))
                continue
            if parameter.get("fixed"):
                problems.append(
                    "%s is fixed; cannot apply (fixed parameters are never "
                    "written; untick it, or make it variable in the study)"
                    % name)
            low, high = parameter.get("min"), parameter.get("max")
            optimum = row.get("optimum")
            try:
                number = float(optimum)
            except (TypeError, ValueError):
                number = None
            if number is not None:
                if low is not None and number < float(low):
                    problems.append("%s=%s is below min %s"
                                    % (name, optimum, low))
                if high is not None and number > float(high):
                    problems.append("%s=%s is above max %s"
                                    % (name, optimum, high))
            allowed = parameter.get("values")
            if allowed and optimum not in allowed:
                problems.append("%s=%r is not one of %r"
                                % (name, optimum, allowed))
            continue
        found, _current = resolve_path(study, name)
        if not found:
            problems.append("unknown parameter: %s; known ids: %s"
                            % (name, known))
            continue
        parameter = index.get(name)
        if parameter:
            low, high = parameter.get("min"), parameter.get("max")
            optimum = row.get("optimum")
            try:
                number = float(optimum)
            except (TypeError, ValueError):
                number = None
            if number is not None:
                if low is not None and number < float(low):
                    problems.append("%s=%s is below min %s"
                                    % (name, optimum, low))
                if high is not None and number > float(high):
                    problems.append("%s=%s is above max %s"
                                    % (name, optimum, high))
    return problems


# T-222: one mesh signature for Apply optimum, the report and the Run tab.
_mesh_signature = mesh_settings.signature


def mesh_staleness(study, optimization=None, workdir=None, study_path=None):
    """Staleness of the optimization Apply would use (T-233: the result
    signature: a mesh change keeps the T-222 wording; a change of the
    contact model, model file or study inputs gives its own reason)."""
    from OptiFEM.core import result_signature
    return result_signature.staleness(study, workdir, optimization=optimization,
                                      study_path=study_path, use_override=False,
                                      only="optimization.json")


def guard_details(study_path, study, optimization, workdir=None):
    """Structured guard refusals: code, message, overridable."""
    details = []
    def add(code, message, overridable=False):
        details.append({"code": code, "message": message,
                        "overridable": bool(overridable)})
    if not isinstance(optimization, dict):
        add("no-optimization", "no optimization.json")
        return details
    if optimization.get("status") != "passed":
        add("status", "optimization status is %r, not passed"
            % optimization.get("status"))
    chosen = optimization.get("chosen") or {}
    if not chosen:
        add("no-chosen", "optimization has no chosen point")
    recorded = optimization.get("study_sha256") or optimization.get("source_sha256")
    if recorded:
        actual = sha256_file(study_path)
        if actual != recorded:
            add("study-hash", "study hash changed: %s != %s"
                % (actual[:12], str(recorded)[:12]), overridable=True)
    artifact_study = optimization.get("study")
    if artifact_study and Path(artifact_study).resolve() != Path(study_path).resolve():
        add("study-path", "optimization belongs to %s, not %s"
            % (artifact_study, study_path))
    # The study side is the effective mesh (study.mesh or the 8 mm / order 1
    # default); results with no recorded or inferable mesh are not compared.
    stale = mesh_staleness(study, optimization, workdir, study_path=study_path)
    if stale["stale"] and stale.get("reason") == "inputs":
        add("inputs", "study inputs changed: %s" % stale["message"],
            overridable=True)
    elif stale["stale"]:
        add("mesh", "mesh changed: %s" % stale["message"], overridable=True)
    try:
        writable = os.access(str(study_path), os.W_OK)
    except OSError:
        writable = False
    if not writable:
        add("read-only", "study is read-only: %s" % study_path)
    return details


def guard(study_path, study, optimization, workdir=None):
    """Reasons Apply must refuse; empty means it may proceed."""
    return [item["message"] for item in
            guard_details(study_path, study, optimization, workdir)]


def log_path(appdata=None):
    if appdata is None:
        try:
            from OptiFEM.core import paraview
            appdata = paraview.appdata_dir()
        except Exception:
            appdata = Path.home() / ".local" / "share" / "FreeCAD"
    return Path(appdata) / "OptiFEM" / "logs" / "apply_optimum.log"


def log_event(message, appdata=None):
    path = log_path(appdata)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("%s %s\n" % (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message))
    except OSError:
        pass


def _atomic_write(path, text):
    path = Path(path)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent),
        prefix=".optifem-", suffix=".tmp", delete=False)
    temp = Path(handle.name)
    try:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.replace(str(temp), str(path))
    except Exception:
        try:
            handle.close()
        except Exception:
            pass
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def backup_dir(appdata=None):
    if appdata is None:
        try:
            from OptiFEM.core import paraview
            appdata = paraview.appdata_dir()
        except Exception:
            appdata = Path.home() / ".local" / "share" / "FreeCAD"
    return Path(appdata) / "OptiFEM" / "backups"


BACKUP_META_SUFFIX = ".meta"
BACKUP_SCHEMA = "optifem/backup/v1"
KEY_LENGTH = 12
# study-<key>-<UTC stamp>[-n][-prerestore].json; untagged (legacy) backups
# are study-<UTC stamp>.json and never match, so they are never chosen.
BACKUP_PATTERN = re.compile(
    r"^study-(?P<key>[0-9a-f]{%d})-(?P<stamp>\d{8}T\d{6}Z?)"
    r"(?:-(?P<n>\d+))?(?P<pre>-prerestore)?\.json$" % KEY_LENGTH)


def study_key(study_path):
    """Short sha256 of the resolved absolute study path (per-study identity)."""
    resolved = os.path.realpath(os.path.abspath(str(study_path)))
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:KEY_LENGTH]


def _same_path(first, second):
    if not first or not second:
        return False
    return (os.path.realpath(os.path.abspath(str(first)))
            == os.path.realpath(os.path.abspath(str(second))))


def parse_backup_name(path):
    """{key, stamp, n, prerestore} for a tagged backup name, else None."""
    match = BACKUP_PATTERN.match(Path(path).name)
    if not match:
        return None
    return {"key": match.group("key"), "stamp": match.group("stamp"),
            "n": int(match.group("n") or 0),
            "prerestore": bool(match.group("pre"))}


def list_backups(directory, key):
    """This study's tagged backups, oldest first."""
    directory = Path(directory)
    if not directory.is_dir():
        return []
    found = []
    for path in directory.glob("study-%s-*.json" % key):
        info = parse_backup_name(path)
        if info and info["key"] == key:
            found.append(((info["stamp"].rstrip("Z"), info["n"],
                           info["prerestore"]), path))
    return [path for _order, path in sorted(found)]


def backup_meta(path):
    try:
        return json.loads(Path(str(path) + BACKUP_META_SUFFIX).read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _make_backup(study_path, directory, kind="apply"):
    """Copy the study to study-<key>-<UTC stamp>.json plus a .meta sidecar.

    Pruning is separate (_prune_backups) so it can protect every backup the
    study's apply history still references.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    key = study_key(study_path)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    tag = "-prerestore" if kind == "pre-restore" else ""
    suffix = 0
    while True:
        name = "%s%s-%s%s%s.json" % (BACKUP_PREFIX, key, stamp,
                                     ("-%d" % suffix) if suffix else "", tag)
        target = directory / name
        if not target.exists():
            break
        suffix += 1
    _atomic_write(target, Path(study_path).read_text(encoding="utf-8"))
    meta = {"schema": BACKUP_SCHEMA, "kind": kind, "key": key,
            "study": os.path.realpath(os.path.abspath(str(study_path))),
            "sha256": sha256_file(target),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        _atomic_write(Path(str(target) + BACKUP_META_SUFFIX),
                      json.dumps(meta, indent=2) + "\n")
    except Exception:
        pass  # the sha256 also lives in the apply history entry
    return target


def _prune_backups(directory, key, protected=(), keep=MAX_BACKUPS):
    """Keep the newest `keep` backups of this key; never delete protected ones."""
    protected = set(os.path.realpath(str(item)) for item in protected if item)
    backups = list_backups(directory, key)
    removed = []
    for old in backups[:-keep] if keep else backups:
        if os.path.realpath(str(old)) in protected:
            continue
        for path in (old, Path(str(old) + BACKUP_META_SUFFIX)):
            try:
                path.unlink()
            except OSError:
                pass
        removed.append(str(old))
    return removed


def marker_path(study_path):
    return Path(study_path).parent / MARKER


UNIT_TO_MM = {"mm": 1.0, "cm": 10.0, "m": 1000.0,
               "in": 25.4, "ft": 304.8}


def _to_mm(value, unit):
    factor = UNIT_TO_MM.get(str(unit or "").lower())
    if factor is None:
        return value
    try:
        return float(value) * factor
    except (TypeError, ValueError):
        return value


def _read_back(obj, key):
    try:
        return obj.get(key)
    except Exception:
        return None


def _same_within(a, b, tolerance=1e-6):
    try:
        return abs(float(a) - float(b)) <= tolerance
    except (TypeError, ValueError):
        return a == b


def _plain_number(value, unit=None):
    """Plain float in millimetres for lengths, else float(value)."""
    if value is None or isinstance(value, bool):
        return value
    getter = getattr(value, "getValueAs", None)
    if callable(getter):
        target = "mm" if str(unit or "").lower() in UNIT_TO_MM else (unit or "mm")
        try:
            return float(getter(target))
        except Exception:
            try:
                return float(value)
            except Exception:
                pass
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def jsonable(value, unit=None, warnings=None, _depth=0):
    """Convert FreeCAD values to JSON-safe primitives.

    Quantity -> float in the parameter unit (mm for lengths); Vector ->
    [x, y, z]; Placement -> [base, rotation]; Matrix -> 16 floats; Enum and
    Path -> str; dict/list/tuple recurse; unknown objects -> str(value) plus a
    warning so the marker never fails on a bookkeeping value.
    """
    warn = warnings.append if isinstance(warnings, list) else (lambda text: None)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if _depth > 12:
        warn("jsonable: depth limit reached, coerced %s to text"
             % type(value).__name__)
        return str(value)
    if isinstance(value, dict):
        return dict((str(key), jsonable(item, unit, warnings, _depth + 1))
                    for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return [jsonable(item, unit, warnings, _depth + 1) for item in value]
    getter = getattr(value, "getValueAs", None)
    if callable(getter):
        target = "mm" if str(unit or "").lower() in UNIT_TO_MM else (unit or "mm")
        try:
            return float(getter(target))
        except Exception:
            try:
                return float(value)
            except Exception:
                pass
    x = getattr(value, "x", None)
    y = getattr(value, "y", None)
    z = getattr(value, "z", None)
    if all(isinstance(item, (int, float)) for item in (x, y, z)):
        return [float(x), float(y), float(z)]
    if hasattr(value, "Base") and hasattr(value, "Rotation"):
        return [jsonable(value.Base, unit, warnings, _depth + 1),
                jsonable(value.Rotation, unit, warnings, _depth + 1)]
    if hasattr(value, "A11"):
        keys = ["A11", "A12", "A13", "A14", "A21", "A22", "A23", "A24",
                "A31", "A32", "A33", "A34", "A41", "A42", "A43", "A44"]
        return [jsonable(getattr(value, key), unit, warnings, _depth + 1)
                for key in keys if hasattr(value, key)]
    if isinstance(value, Path) or hasattr(value, "__fspath__"):
        try:
            return os.fspath(value)
        except Exception:
            return str(value)
    if "enum" in type(value).__name__.lower():
        return str(value)
    warn("jsonable: coerced %s to text" % type(value).__name__)
    return str(value)


def _constraint_list(sketch):
    return list(getattr(sketch, "Constraints", []) or [])


def _constraint_name(sketch, index):
    try:
        item = _constraint_list(sketch)[index]
    except Exception:
        return None
    for key in ("Name", "Label", "DisplayName"):
        value = item.get(key) if isinstance(item, dict) else getattr(item, key, None)
        if value:
            return str(value)
    return None


def _constraint_read(sketch, index):
    try:
        value = sketch.getDatum(index)
        if value is not None:
            return value
    except Exception:
        pass
    try:
        item = _constraint_list(sketch)[index]
        return item.get("Value") if isinstance(item, dict) \
            else getattr(item, "Value", None)
    except Exception:
        return None


def _resolve_constraint(sketch, spec):
    items = _constraint_list(sketch)
    name = getattr(sketch, "Name", "sketch")
    if isinstance(spec, int) or (isinstance(spec, str)
                                 and spec.strip().lstrip("-").isdigit()):
        number = int(spec)
        if 0 <= number < len(items):
            return number
        if 1 <= number <= len(items):
            return number - 1
        raise ApplyError("constraint index out of range: %s on %s (0..%d)"
                         % (spec, name, len(items) - 1))
    if not isinstance(spec, str) or not spec:
        raise ApplyError("constraint name missing on %s" % name)
    matches = [i for i in range(len(items))
               if _constraint_name(sketch, i) == spec]
    if not matches:
        raise ApplyError("unknown constraint: %s on %s" % (spec, name))
    if len(matches) > 1:
        raise ApplyError("ambiguous constraint: %s on %s (indices %s)"
                         % (spec, name, matches))
    return matches[0]


def _quantity(value, unit):
    value = _to_mm(value, unit)
    try:
        import FreeCAD  # type: ignore
        return FreeCAD.Units.Quantity(
            value, "mm" if str(unit or "").lower() in UNIT_TO_MM else (unit or ""))
    except Exception:
        return value


def preflight_bindings(doc, study, rows):
    """Resolve every selected binding before any write; returns (plan, errors)."""
    if not doc:
        return [], []
    index = parameter_index(study)
    plan, errors = [], []
    for row in rows:
        if not row.get("selected", True):
            continue
        name = str(row["parameter"])
        parameter = index.get(name) or {}
        binding = parameter.get("binding") or {}
        kind = str(binding.get("kind") or "")
        entry = {"parameter": name, "kind": kind, "binding": binding,
                 "row": row, "object": None, "property": None,
                 "index": None, "before": None, "unit": parameter.get("unit")}
        try:
            if kind == "property":
                obj_name = binding.get("object")
                prop = binding.get("property")
                entry["object"], entry["property"] = obj_name, prop
                obj = doc.getObject(obj_name) if obj_name else None
                if obj is None:
                    raise ApplyError("object not found: %s" % obj_name)
                entry["before"] = _read_back(obj, prop)
            elif kind in ("spreadsheet", "alias"):
                obj_name = binding.get("object")
                alias = binding.get("alias") or binding.get("cell")
                entry["object"], entry["property"] = obj_name, alias
                obj = doc.getObject(obj_name) if obj_name else None
                if obj is None:
                    raise ApplyError("spreadsheet not found: %s" % obj_name)
                entry["before"] = _read_back(obj, alias)
            elif kind in ("constraint", "sketch"):
                obj_name = binding.get("sketch") or binding.get("object")
                spec = binding.get("constraint_index",
                                   binding.get("index",
                                               binding.get("constraint")))
                entry["object"] = obj_name
                sketch = doc.getObject(obj_name) if obj_name else None
                if sketch is None:
                    raise ApplyError("sketch not found: %s" % obj_name)
                if not hasattr(sketch, "setDatum"):
                    raise ApplyError("sketch has no setDatum: %s" % obj_name)
                position = _resolve_constraint(sketch, spec)
                entry["index"] = position
                entry["property"] = _constraint_name(sketch, position) or spec
                before = _constraint_read(sketch, position)
                if before is None:
                    raise ApplyError(
                        "cannot read constraint %s on %s (index %d)"
                        % (entry["property"], obj_name, position))
                entry["before"] = before
            elif kind == "expression":
                obj_name = binding.get("sketch") or binding.get("object")
                expr = binding.get("constraint") or binding.get("expression")
                entry["object"], entry["property"] = obj_name, expr
                if doc.getObject(obj_name) is None:
                    raise ApplyError("object not found: %s" % obj_name)
            else:
                raise ApplyError("unknown binding kind: %r" % kind)
        except ApplyError as exc:
            errors.append("%s: %s" % (name, exc))
            continue
        except Exception as exc:
            errors.append("%s: %s: %s" % (name, type(exc).__name__, exc))
            continue
        plan.append(entry)
    return plan, errors


def apply_to_document(doc, study, rows, plan=None):
    """Push selected bindings into the document; returns the model record."""
    if not doc:
        return {"ok": None, "reason": "no active document",
                "document": None, "parameters": [],
                "recompute": {"ok": None, "error": None,
                              "failed_objects": []}}
    index = parameter_index(study)
    plan_map = {str(item.get("parameter")): item for item in (plan or [])}
    records = []
    for row in rows:
        if not row.get("selected", True):
            continue
        name = str(row["parameter"])
        parameter = index.get(name) or {}
        binding = parameter.get("binding") or {}
        kind = str(binding.get("kind") or "")
        entry = plan_map.get(name) or {}
        record = {"parameter": name, "kind": kind, "object": None,
                  "property": None, "index": None, "before": None,
                  "after": None, "ok": False, "error": None}
        try:
            if kind == "property":
                obj_name = binding.get("object")
                prop = binding.get("property")
                record["object"], record["property"] = obj_name, prop
                obj = doc.getObject(obj_name) if obj_name else None
                if obj is None:
                    record["error"] = "object not found: %s" % obj_name
                else:
                    record["before"] = _plain_number(
                        _read_back(obj, prop))
                    obj.set(prop, _to_mm(row["optimum"],
                                         parameter.get("unit")))
                    record["after"] = _plain_number(
                        _read_back(obj, prop))
                    record["ok"] = True
            elif kind in ("spreadsheet", "alias"):
                obj_name = binding.get("object")
                alias = binding.get("alias") or binding.get("cell")
                record["object"], record["property"] = obj_name, alias
                obj = doc.getObject(obj_name) if obj_name else None
                if obj is None:
                    record["error"] = "spreadsheet not found: %s" % obj_name
                else:
                    record["before"] = _plain_number(
                        _read_back(obj, alias))
                    obj.set(alias, row["optimum"])
                    record["after"] = _plain_number(_read_back(obj, alias))
                    record["ok"] = True
            elif kind in ("constraint", "sketch"):
                obj_name = entry.get("object") or binding.get("sketch") \
                    or binding.get("object")
                position = entry.get("index")
                record["object"] = obj_name
                record["index"] = position
                record["property"] = entry.get("property")
                sketch = doc.getObject(obj_name) if obj_name else None
                if sketch is None:
                    record["error"] = "sketch not found: %s" % obj_name
                elif position is None:
                    record["error"] = "constraint not resolved on %s" % obj_name
                elif not hasattr(sketch, "setDatum"):
                    record["error"] = "sketch has no setDatum: %s" % obj_name
                else:
                    record["before"] = _plain_number(
                        entry.get("before")
                        if entry.get("before") is not None
                        else _constraint_read(sketch, position))
                    sketch.setDatum(position, _quantity(
                        row["optimum"], parameter.get("unit")))
                    record["after"] = _plain_number(
                        _constraint_read(sketch, position))
                    record["ok"] = True
            elif kind == "expression":
                obj_name = binding.get("sketch") or binding.get("object")
                expr = binding.get("constraint") or binding.get("expression")
                record["object"], record["property"] = obj_name, expr
                obj = doc.getObject(obj_name) if obj_name else None
                if obj is None:
                    record["error"] = "object not found: %s" % obj_name
                elif hasattr(obj, "setExpression"):
                    obj.setExpression(expr, str(row["optimum"]))
                    record["after"] = _read_back(obj, expr)
                    record["ok"] = True
                else:
                    record["error"] = "object has no setExpression: %s" % obj_name
            else:
                record["error"] = "unknown binding kind: %r" % kind
        except Exception as exc:
            record["error"] = "%s: %s" % (type(exc).__name__, exc)
            record["ok"] = False
        records.append(record)

    failed_objects = []
    recompute = {"ok": None, "error": None, "failed_objects": []}
    try:
        doc.recompute()
        recompute["ok"] = True
        for obj in getattr(doc, "Objects", []) or []:
            state = str(getattr(obj, "State", "") or "")
            if "Invalid" in state or "Error" in state:
                failed_objects.append(getattr(obj, "Name", str(obj)))
        recompute["failed_objects"] = failed_objects
    except Exception as exc:
        recompute["ok"] = False
        recompute["error"] = "%s: %s" % (type(exc).__name__, exc)

    for record in records:
        if not record["ok"]:
            continue
        # Read-back after recompute; some engines update only then.
        try:
            obj = doc.getObject(record["object"])
            if record.get("kind") in ("constraint", "sketch"):
                value = _constraint_read(obj, record.get("index"))
            else:
                value = _read_back(obj, record["property"])
        except Exception:
            value = None
        record["after"] = _plain_number(value)
        expected = None
        for row in rows:
            if str(row["parameter"]) == record["parameter"]:
                expected = row["optimum"]
                if record.get("kind") in ("property", "constraint", "sketch"):
                    parameter = index.get(record["parameter"]) or {}
                    expected = _to_mm(expected, parameter.get("unit"))
                break
        if not _same_within(value, expected):
            record["ok"] = False
            record["error"] = "%s.%s expected %r, got %r" % (
                record["object"], record["property"], expected, value)

    model_ok = (recompute["ok"] is True
                and not failed_objects
                and all(record["ok"] for record in records))
    reasons = ["%s: %s" % (record["parameter"], record["error"])
               for record in records if record["error"]]
    if recompute["error"]:
        reasons.append("recompute: " + recompute["error"])
    if failed_objects:
        reasons.append("recompute failed for: " + ", ".join(failed_objects))
    return {"ok": model_ok, "reason": "; ".join(reasons) or None,
            "document": getattr(doc, "Name", None),
            "parameters": records, "recompute": recompute}


def verify_applied(study_path, rows, hash_before, expect_change=True):
    """Problems after a write: values not written, or an expected change missing."""
    problems = []
    try:
        study = load_json(study_path)
    except ApplyError as exc:
        return [str(exc)]
    index, positions, _duplicates, _invalid = parameter_table(study)
    for row in rows:
        if not row.get("selected", True):
            continue
        name = str(row["parameter"])
        kind = row.get("kind")
        if kind is None:
            kind = "parameter" if name in index else "path"
        optimum = row.get("optimum")
        if kind == "parameter":
            position = row.get("index")
            if position is None:
                position = positions.get(name)
            parameters = study.get("parameters") or []
            found = position is not None and position < len(parameters)
            current = (parameters[position].get("value") if found else None)
        else:
            found, current = resolve_path(study, name)
        same = False
        if found:
            try:
                same = float(current) == float(optimum)
            except (TypeError, ValueError):
                same = current == optimum
        if not same:
            problems.append("%s is %r, expected %r"
                            % (name, current, optimum))
    if expect_change:
        try:
            if sha256_file(study_path) == hash_before:
                problems.append("study hash unchanged; nothing was written")
        except OSError as exc:
            problems.append("cannot re-read study: %s" % exc)
    return problems


def _current_value(study, row):
    index, positions, _duplicates, _invalid = parameter_table(study)
    name = str(row.get("parameter"))
    kind = row.get("kind")
    if kind is None:
        kind = "parameter" if name in index else "path"
    if kind == "parameter":
        position = row.get("index")
        if position is None:
            position = positions.get(name)
        parameters = study.get("parameters") or []
        if position is None or position >= len(parameters):
            return False, None
        return True, parameters[position].get("value")
    return resolve_path(study, name)


def _rollback(study_path, original_text, study_changed, doc, model):
    errors = []
    if study_changed:
        try:
            _atomic_write(study_path, original_text)
        except Exception as exc:
            errors.append("study rollback: %s" % exc)
    if doc is not None and model is not None:
        try:
            result = _restore_document(doc, {"model": model})
            for record in result.get("parameters") or []:
                if not record.get("ok"):
                    errors.append(
                        "rollback failed: %s.%s still %r"
                        % (record.get("object"), record.get("property"),
                           record.get("after")))
        except Exception as exc:
            errors.append("rollback failed: %s" % exc)
        try:
            doc.Modified = True
        except Exception:
            pass
    # T-215: the marker is written only after a verified apply, so the one on
    # disk is the previous apply's record; keep its history intact.
    return errors


def apply(study_path, optimization, rows=None, appdata=None, backup_directory=None,
          override=False, doc=None):
    """Apply selected rows transactionally; never leave a partial write."""
    study_path = Path(study_path)
    if not study_path.is_file():
        raise ApplyError("study not found: %s" % study_path)
    original_text = study_path.read_text(encoding="utf-8")
    before = sha256_file(study_path)
    study = load_json(study_path)
    details = guard_details(study_path, study, optimization)
    blockers = [item for item in details
                if not item.get("overridable") or not override]
    if blockers:
        raise ApplyBlocked("; ".join(item["message"] for item in blockers),
                           details)
    if rows is None:
        rows = preview(study, optimization)
    problems = validate_rows(study, rows)
    if problems:
        raise ApplyError("; ".join(problems))
    selected = [row for row in rows if row.get("selected", True)]
    if not selected:
        raise ApplyError("no parameters selected")
    plan, preflight_errors = preflight_bindings(doc, study, selected)
    if preflight_errors:
        message = "; ".join(preflight_errors)
        log_event("preflight failed: " + message, appdata)
        raise ApplyError(message)
    warnings = collect_warnings(study, selected)
    for warning in warnings:
        log_event("warning: " + warning, appdata)
    ring_problems = geometry_check.preflight_ring(study, selected)
    if ring_problems:
        message = "; ".join(ring_problems)
        log_event("preflight failed: " + message, appdata)
        raise ApplyError(message)

    updated = json.loads(original_text)
    changed, already = [], []
    for row in selected:
        found, current = _current_value(study, row)
        if found and _same_within(current, row["optimum"]):
            already.append(row["parameter"])
            continue
        changed.append(row)
        set_path(updated, row["parameter"], row["optimum"], row=row)
    study_changed = bool(changed)
    text = json.dumps(updated, indent=2)
    if original_text.endswith("\n"):
        text += "\n"

    directory = Path(backup_directory) if backup_directory else backup_dir(appdata)
    prior_history = load_history(study_path)[0]
    backup = _make_backup(study_path, directory)
    backup_sha = sha256_file(backup)

    if study_changed:
        try:
            _atomic_write(study_path, text)
        except Exception as exc:
            log_event("study write failed: %s" % exc, appdata)
            raise ApplyError("study write failed; nothing changed: %s" % exc)
        after = sha256_file(study_path)
        verify = verify_applied(study_path, selected, before,
                                expect_change=True)
        if after == before or verify:
            _rollback(study_path, original_text, True, None, None)
            message = ("nothing changed: " + "; ".join(verify)) if verify \
                else "nothing changed: study hash unchanged after write"
            log_event(message, appdata)
            raise ApplyError(message)
    else:
        after = before

    # T-216: snapshot the touched objects and their dependents before the
    # model is written, so the geometry check flags only regressions.
    baseline = None
    if doc is not None:
        try:
            baseline = geometry_check.snapshot(
                doc, [entry.get("object") for entry in plan])
        except Exception as exc:
            log_event("geometry baseline unavailable: %s" % exc, appdata)
            baseline = None
    # G-097: the console of a recompute of the unchanged model, so the
    # makeElementFace rule blocks only on new face problems.
    console_before = None
    if doc is not None:
        try:
            console_before = geometry_check.console_baseline(
                doc, [entry.get("object") for entry in plan])
        except Exception as exc:
            log_event("console baseline unavailable: %s" % exc, appdata)
            console_before = None
    console = geometry_check.ConsoleCapture()
    with console:
        model = apply_to_document(doc, study, selected, plan=plan)
    geometry = geometry_check.validate_document(
        doc, model.get("parameters"), console.lines, baseline=baseline,
        console_baseline=console_before)
    geometry["console_capture"] = getattr(console, "mode", None) or "unavailable"
    if model.get("ok") is True and geometry.get("valid") is False:
        rollback_errors = _rollback(study_path, original_text, study_changed,
                                    doc, model)
        try:
            doc.recompute()
        except Exception:
            pass
        message = "applied geometry is invalid: %s" % (
            geometry.get("reason") or "geometry check failed")
        if rollback_errors:
            message += "; rollback: " + "; ".join(rollback_errors)
        log_event(message, appdata)
        raise ApplyError(message)
    if model.get("ok") is False:
        rollback_errors = _rollback(study_path, original_text, study_changed,
                                    doc, model)
        reason = model.get("reason") or "binding failure"
        if rollback_errors:
            message = "; ".join(rollback_errors)
        else:
            message = "nothing changed: model update failed: %s" % reason
        log_event(message, appdata)
        raise ApplyError(message)
    if model.get("ok") is None:
        warnings.append("study updated; model not changed: %s"
                        % (model.get("reason") or "no document"))

    marker = marker_path(study_path)
    payload = {
        "schema": SCHEMA,
        "optimum_id": (optimization.get("chosen") or {}).get("id")
                      or (optimization.get("chosen") or {}).get("param_hash"),
        "study": str(study_path),
        "hash_before": before,
        "hash_after": after,
        "parameters": [dict(row) for row in selected],
        "backup": str(backup),
        "override": bool(override),
        "guard_reasons": [item["message"] for item in details],
        "model": model,
        "geometry": geometry,
        "study_changed": study_changed,
        "already_equal": not study_changed,
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    entry = {
        "study": str(study_path),
        "key": study_key(study_path),
        "optimum_id": payload["optimum_id"],
        "backup": str(backup),
        "backup_sha256": backup_sha,
        "hash_before": before,
        "hash_after": after,
        "parameters": payload["parameters"],
        "override": bool(override),
        "study_changed": study_changed,
        "already_equal": not study_changed,
        "model": model,
        "document": model.get("document"),
        "document_file": (getattr(doc, "FileName", None) or None)
        if doc else None,
        "applied_at": payload["applied_at"],
        # T-217: the pre-apply geometry state, so Restore original
        # parameters can tell pre-existing CAD problems from regressions.
        "geometry_baseline": baseline,
    }
    payload["backup_sha256"] = backup_sha
    payload["document_file"] = entry["document_file"]
    payload["history"] = prior_history + [entry]
    try:
        _atomic_write(study_path.parent / "geometry_warnings.json",
                      json.dumps(jsonable({
                          "valid": geometry.get("valid"),
                          "reason": geometry.get("reason"),
                          "warnings": geometry.get("warnings"),
                          "checked": geometry.get("checked"),
                      }), indent=2) + "\n")
    except Exception:
        pass
    record = jsonable(payload, warnings=warnings)
    marker_incomplete = None
    try:
        _atomic_write(marker, json.dumps(record, indent=2) + "\n")
    except Exception as exc:
        # Bookkeeping only: the study and model are already verified, so the
        # applied values stay and the message says the record is incomplete.
        marker_incomplete = "%s: %s" % (type(exc).__name__, exc)
        warnings.append("applied, but restore record incomplete: %s"
                        % marker_incomplete)
        log_event("applied, but restore record incomplete: %s"
                  % marker_incomplete, appdata)
        try:
            doc.Modified = True
        except Exception:
            pass
    else:
        _prune_backups(directory, study_key(study_path),
                       protected=[item.get("backup")
                                  for item in payload["history"]])

    notes = geometry_check.model_notes(geometry.get("warnings"))
    model_note = geometry_check.note_text(notes)
    if model_note:
        log_event("apply " + model_note, appdata)

    if study_changed:
        message = "Applied %d parameter(s)" % len(changed)
    else:
        message = "study already matches the optimum"
    if already and study_changed:
        message += " (%d already equal)" % len(already)
    if marker_incomplete:
        message += ("; applied, but restore record incomplete: %s"
                    % marker_incomplete)
    log_event("applied override=%s backup=%s parameters=%s study_changed=%s "
              "warnings=%s" % (bool(override), backup, len(selected),
                               study_changed, len(warnings)), appdata)
    return {"backup": str(backup), "before": before, "after": after,
            "parameters": selected, "marker": str(marker),
            "marker_ok": marker_incomplete is None,
            "marker_error": marker_incomplete,
            "override": bool(override),
            "guard_reasons": payload["guard_reasons"],
            "warnings": warnings, "model": model,
            "geometry": geometry,
            "model_notes": notes, "model_note": model_note,
            "study_changed": study_changed,
            "already_equal": not study_changed,
            "message": message}


class ApplyHandler:
    """Headless accept path used by the dialog and tests."""

    def __init__(self, study_path, optimization, appdata=None,
                 backup_directory=None, doc=None):
        self.study_path = Path(study_path)
        self.optimization = optimization
        self.appdata = appdata
        self.backup_directory = backup_directory
        self.doc = doc

    def submit(self, rows, override=False):
        try:
            result = apply(self.study_path, self.optimization, rows=rows,
                           appdata=self.appdata,
                           backup_directory=self.backup_directory,
                           override=override, doc=self.doc)
        except Exception as exc:  # ApplyError included; never swallow
            log_event("failed override=%s: %s: %s"
                      % (override, type(exc).__name__, exc), self.appdata)
            raise
        return result


def _restore_document(doc, data):
    if not doc:
        return {"ok": None, "reason": "no active document",
                "document": None, "parameters": [],
                "recompute": {"ok": None, "error": None,
                              "failed_objects": []}}
    model = (data or {}).get("model") or {}
    source_records = model.get("parameters") or []
    if not source_records:
        return {"ok": None, "reason": "model not restored: no binding record",
                "document": getattr(doc, "Name", None), "parameters": [],
                "recompute": {"ok": None, "error": None,
                              "failed_objects": []}}
    records = []
    for record in source_records:
        # Even a record whose read-back failed may have been written; attempt
        # the rollback and let the verification decide.
        obj_name = record.get("object")
        prop = record.get("property")
        try:
            obj = doc.getObject(obj_name) if obj_name else None
            if obj is None:
                records.append(dict(record, ok=False,
                                    error="object not found: %s" % obj_name))
                continue
            kind = record.get("kind")
            if kind in ("constraint", "sketch"):
                position = record.get("index")
                if position is None:
                    raise ApplyError("constraint index missing for %s" % obj_name)
                if not hasattr(obj, "setDatum"):
                    raise ApplyError("sketch has no setDatum: %s" % obj_name)
                obj.setDatum(position, record.get("before"))
                records.append(dict(record, ok=True,
                                    after=_constraint_read(obj, position)))
            else:
                obj.set(prop, record.get("before"))
                records.append(dict(record, ok=True,
                                    after=_read_back(obj, prop)))
        except Exception as exc:
            records.append(dict(record, ok=False,
                                error="%s: %s" % (type(exc).__name__, exc)))
    recompute = {"ok": None, "error": None, "failed_objects": []}
    try:
        doc.recompute()
        recompute["ok"] = True
    except Exception as exc:
        recompute["ok"] = False
        recompute["error"] = "%s: %s" % (type(exc).__name__, exc)
    for record in records:
        if not record.get("ok"):
            continue
        try:
            obj = doc.getObject(record.get("object"))
            if record.get("kind") in ("constraint", "sketch"):
                value = _constraint_read(obj, record.get("index"))
            else:
                value = _read_back(obj, record.get("property"))
        except Exception:
            value = None
        record["after"] = value
        if not _same_within(value, record.get("before")):
            record["ok"] = False
            record["error"] = "%s.%s expected %r, got %r" % (
                record.get("object"), record.get("property"),
                record.get("before"), value)
    ok = (recompute["ok"] is True and all(r.get("ok") for r in records))
    return {"ok": ok, "reason": None if ok else "restore model failed",
            "document": getattr(doc, "Name", None), "parameters": records,
            "recompute": recompute}


class RestoreDrift(ApplyError):
    """Restore refused because the study changed since the apply."""

    def __init__(self, message, plan=None):
        super().__init__(message)
        self.plan = plan or {}


# Top-level marker fields mirrored from the newest history entry, so
# is_stale() and older readers keep working after a partial undo.
_MARKER_FIELDS = ("optimum_id", "study", "hash_before", "hash_after",
                  "parameters", "backup", "backup_sha256", "override",
                  "model", "study_changed", "already_equal", "applied_at",
                  "document_file")


def _read_marker(study_path):
    marker = marker_path(study_path)
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _legacy_entry(marker):
    model = marker.get("model") or {}
    return {
        "study": marker.get("study"),
        "key": None,
        "optimum_id": marker.get("optimum_id"),
        "backup": marker.get("backup"),
        "backup_sha256": None,
        "hash_before": marker.get("hash_before"),
        "hash_after": marker.get("hash_after"),
        "parameters": marker.get("parameters") or [],
        "override": bool(marker.get("override")),
        "study_changed": marker.get("study_changed"),
        "already_equal": marker.get("already_equal"),
        "model": model,
        "document": model.get("document"),
        "document_file": marker.get("document_file"),
        "applied_at": marker.get("applied_at"),
        "legacy": True,
    }


def load_history(study_path):
    """(entries oldest-first, marker, problem) for THIS study only.

    A marker recorded for another study path yields no entries and a
    problem, so a copied folder never restores someone else's backups.
    """
    marker = _read_marker(study_path)
    if marker is None:
        return [], None, None
    recorded = marker.get("study")
    if recorded and not _same_path(recorded, study_path):
        return [], marker, ("apply history was recorded for %s, not %s"
                            % (recorded, study_path))
    history = marker.get("history")
    if isinstance(history, list):
        entries = [item for item in history if isinstance(item, dict)]
        foreign = [item for item in entries if item.get("study")
                   and not _same_path(item.get("study"), study_path)]
        if foreign:
            return [], marker, ("apply history entry belongs to %s"
                                % foreign[0].get("study"))
        return entries, marker, None
    if marker.get("backup"):
        return [_legacy_entry(marker)], marker, None
    return [], marker, "applied_optimum.json has no backup record"


def _study_identity(study):
    if not isinstance(study, dict):
        return None
    parts = sorted(str((item or {}).get("name"))
                   for item in study.get("parts") or []
                   if isinstance(item, dict))
    params = sorted(str(item.get("id") or item.get("name"))
                    for item in study.get("parameters") or []
                    if isinstance(item, dict))
    return parts, params


def _validate_backup(entry, study_path, current_study):
    """Problem text when the entry's backup must not be restored, else None."""
    backup = entry.get("backup")
    if not backup:
        return "the apply record has no backup"
    path = Path(backup)
    if not path.is_file():
        return "backup missing: %s" % backup
    info = parse_backup_name(path)
    key = study_key(study_path)
    if info is not None and info["key"] != key:
        return "backup %s belongs to another study (key %s, this study %s)" % (
            path.name, info["key"], key)
    actual = sha256_file(path)
    if entry.get("legacy"):
        if entry.get("hash_before") and actual == entry.get("hash_before"):
            return None
        try:
            backup_study = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return "legacy backup %s is not valid JSON: %s" % (path.name, exc)
        if _study_identity(backup_study) != _study_identity(current_study) \
                or _study_identity(backup_study) is None:
            return ("legacy backup %s does not match this study (different "
                    "parts or parameters) and its hash is not the apply's "
                    "hash_before" % path.name)
        return None
    if info is None:
        return "backup %s is not tagged for this study" % path.name
    expected = entry.get("backup_sha256")
    if not expected:
        return "backup %s has no recorded sha256" % path.name
    if actual != expected:
        return "backup %s changed: sha256 %s != recorded %s" % (
            path.name, actual[:12], str(expected)[:12])
    return None


def _open_documents():
    try:
        import FreeCAD  # type: ignore
        return list((FreeCAD.listDocuments() or {}).values())
    except Exception:
        return []


def _open_document(path):
    import FreeCAD  # type: ignore
    return FreeCAD.openDocument(str(path))


def resolve_document(entry, study_path, study=None, doc=None, documents=None):
    """(document or None, info) for the document the apply changed.

    Match the recorded FileName first, then the recorded Name, against the
    given doc and the open documents. Never returns a different document.
    """
    name = entry.get("document")
    filename = entry.get("document_file")
    records = (entry.get("model") or {}).get("parameters") or []
    info = {"name": name, "file": filename, "status": None, "reason": None,
            "open_path": None}
    if not records or not (name or filename):
        info["status"] = "none"
        info["reason"] = "the apply did not change a model"
        return None, info
    candidates = []
    pool = [doc] if doc else []
    pool += list(documents) if documents is not None else _open_documents()
    for item in pool:
        if item and not any(item is seen for seen in candidates):
            candidates.append(item)
    if filename:
        for item in candidates:
            current = getattr(item, "FileName", "") or ""
            if current and _same_path(current, filename):
                info["status"] = "open"
                info["name"] = getattr(item, "Name", name)
                return item, info
    if name:
        for item in candidates:
            if getattr(item, "Name", None) != name:
                continue
            current = getattr(item, "FileName", "") or ""
            if filename and current and not _same_path(current, filename):
                continue  # same Name, different file: not ours
            info["status"] = "open"
            return item, info
    path = None
    if filename and Path(filename).is_file():
        path = Path(filename)
    else:
        base = (study or {}).get("base_document") if isinstance(study, dict) \
            else None
        if base:
            candidate = Path(base)
            if not candidate.is_absolute():
                candidate = Path(study_path).parent / candidate
            if candidate.is_file():
                path = candidate
    if path is not None:
        info["status"] = "closed"
        info["open_path"] = str(path)
        info["reason"] = "document not open; it will be opened from %s" % path
        return None, info
    info["status"] = "missing"
    info["reason"] = ("document %s is not open and no file was found"
                      % (filename or name))
    return None, info


def _model_value(doc, record):
    try:
        obj = doc.getObject(record.get("object"))
        if obj is None:
            return None
        if record.get("kind") in ("constraint", "sketch"):
            return _plain_number(_constraint_read(obj, record.get("index")))
        return _plain_number(_read_back(obj, record.get("property")))
    except Exception:
        return None


def _model_rows(doc, entry):
    rows, drift = [], []
    for record in (entry.get("model") or {}).get("parameters") or []:
        current = _model_value(doc, record) if doc is not None else None
        row = {"parameter": record.get("parameter"),
               "object": record.get("object"),
               "property": record.get("property"),
               "index": record.get("index"),
               "current": current, "applied": record.get("after"),
               "restored": record.get("before")}
        rows.append(row)
        if doc is not None and record.get("after") is not None \
                and not _same_within(current, record.get("after")):
            drift.append("%s (%s.%s) is %r in the model, the apply set %r"
                         % (record.get("parameter"), record.get("object"),
                            record.get("property"), current,
                            record.get("after")))
    return rows, drift


def _record_key(record):
    if record.get("kind") in ("constraint", "sketch"):
        return (record.get("object"), "index", record.get("index"))
    return (record.get("object"), "property", record.get("property"))


def combined_model_records(entries):
    """T-217: one record per bound value across the undone entries.

    'before' comes from the earliest entry that touched the value (the
    original), 'after' from the latest one (what the model should hold now,
    used for the drift check).
    """
    merged, order = {}, []
    for entry in entries:
        for record in (entry.get("model") or {}).get("parameters") or []:
            if not isinstance(record, dict):
                continue
            key = _record_key(record)
            if key not in merged:
                merged[key] = dict(record)
                order.append(key)
            else:
                merged[key]["after"] = record.get("after")
    return [merged[key] for key in order]


def _undo_entry(entries):
    """Synthetic entry for the undone span: oldest backup, combined model."""
    oldest, top = entries[0], entries[-1]
    source = top
    for item in reversed(entries):
        if (item.get("model") or {}).get("parameters"):
            source = item
            break
    model = dict(source.get("model") or {})
    model["parameters"] = combined_model_records(entries)
    return dict(oldest, model=model, document=source.get("document"),
                document_file=source.get("document_file"))


def _study_rows(current_study, backup_study, entry):
    rows = []
    for row in entry.get("parameters") or []:
        if not isinstance(row, dict) or not row.get("selected", True):
            continue
        _found, current = _current_value(current_study, row)
        _found, restored = _current_value(backup_study, row)
        parameter = parameter_index(backup_study).get(
            str(row.get("parameter"))) or {}
        rows.append({"parameter": row.get("parameter"), "current": current,
                     "restored": restored,
                     "unit": row.get("unit") or parameter.get("unit") or ""})
    return rows


def _undo_parameters(entries):
    """Selected parameter rows of every undone entry, first occurrence wins."""
    seen, rows = set(), []
    for entry in entries:
        for row in entry.get("parameters") or []:
            if not isinstance(row, dict) or not row.get("selected", True):
                continue
            name = str(row.get("parameter"))
            if name in seen:
                continue
            seen.add(name)
            rows.append(row)
    return rows


def _undo_count(history, steps):
    if steps is None:
        return len(history)
    try:
        steps = int(steps)
    except (TypeError, ValueError):
        raise ApplyError("steps must be a positive integer, not %r" % steps)
    if steps < 1:
        raise ApplyError("steps must be a positive integer, not %r" % steps)
    return min(steps, len(history))


def applies_text(count):
    return "%d %s" % (count, "apply" if count == 1 else "applies")


def restore_plan(study_path, appdata=None, backup_directory=None, doc=None,
                 documents=None, resolve_model=True, steps=None):
    """Everything the confirmation needs about Restore original parameters.

    T-217: by default the whole history is unwound: the study goes back to
    the OLDEST entry's backup and every bound value to its earliest 'before'.
    steps=N (API/tests only) undoes just the newest N applies. Drift is
    checked against the newest entry. Raises ApplyError when this study has
    nothing restorable.
    """
    study_path = Path(study_path)
    if not study_path.is_file():
        raise ApplyError("study not found: %s" % study_path)
    history, _marker, problem = load_history(study_path)
    if problem:
        raise ApplyError("nothing to restore: %s" % problem)
    if not history:
        raise ApplyError("nothing to restore: no Apply optimum history for %s"
                         % study_path)
    count = _undo_count(history, steps)
    undone = history[-count:]
    oldest, top = undone[0], undone[-1]
    current_study = load_json(study_path)
    invalid = _validate_backup(oldest, study_path, current_study)
    if invalid:
        raise ApplyError("cannot restore: %s" % invalid)
    backup_study = load_json(oldest["backup"])
    current_hash = sha256_file(study_path)
    drift = []
    study_drift = bool(top.get("hash_after")) and \
        current_hash != top.get("hash_after")
    if study_drift:
        drift.append("study.json changed since the apply of %s (hash %s, the "
                     "apply wrote %s); your edits since the apply will be "
                     "lost (a copy is kept)"
                     % (top.get("applied_at"), current_hash[:12],
                        str(top.get("hash_after"))[:12]))
    target_entry = _undo_entry(undone)
    target, info = (None, {"status": "unchecked",
                           "name": target_entry.get("document"),
                           "file": target_entry.get("document_file"),
                           "reason": None, "open_path": None})
    if resolve_model:
        target, info = resolve_document(target_entry, study_path,
                                        current_study, doc=doc,
                                        documents=documents)
    model_rows, model_drift = _model_rows(target, target_entry)
    study_rows = _study_rows(current_study, backup_study,
                             {"parameters": _undo_parameters(undone)})
    return {
        "study": str(study_path),
        "key": study_key(study_path),
        "entry": top,
        "oldest": oldest,
        "target_entry": target_entry,
        "undone": count,
        "full": count == len(history),
        "steps": steps,
        "depth": len(history),
        "remaining": len(history) - count,
        "history": history,
        "applied_at": top.get("applied_at"),
        "first_applied_at": oldest.get("applied_at"),
        "optimum_id": top.get("optimum_id"),
        "backup": oldest.get("backup"),
        "legacy": bool(oldest.get("legacy")),
        "current_hash": current_hash,
        "study_drift": study_drift,
        "drift": drift,
        "model_drift": model_drift,
        "parameters": study_rows,
        "model_parameters": model_rows,
        "document": info,
        "_doc": target,
    }


def restorable(study_path, appdata=None, backup_directory=None):
    """The newest restorable history entry for this study, else None."""
    summary = restore_summary(study_path, appdata, backup_directory)
    return summary["entry"] if summary else None


def restore_summary(study_path, appdata=None, backup_directory=None):
    """{entry, count, first_applied_at} for the Restore button, else None."""
    if not study_path:
        return None
    try:
        plan = restore_plan(study_path, appdata, backup_directory,
                            resolve_model=False)
    except Exception:
        return None
    return {"entry": plan["entry"], "count": plan["undone"],
            "first_applied_at": plan["first_applied_at"],
            "optimum_id": plan["optimum_id"]}


def _marker_payload(history):
    top = history[-1]
    payload = {"schema": SCHEMA}
    for key in _MARKER_FIELDS:
        payload[key] = top.get(key)
    payload["history"] = history
    return payload


def _revert_model_to(doc, records, values):
    """Put the captured pre-restore values back (restore rollback)."""
    replay = []
    for record in records:
        value = values.get(id(record))
        if value is None or _same_within(_model_value(doc, record), value):
            continue  # unreadable, or never changed by the failed revert
        replay.append(dict(record, before=value))
    if not replay:
        return []
    errors = []
    try:
        result = _restore_document(doc, {"model": {"parameters": replay}})
        for record in result.get("parameters") or []:
            if not record.get("ok"):
                errors.append("%s.%s still %r" % (record.get("object"),
                                                  record.get("property"),
                                                  record.get("after")))
    except Exception as exc:
        errors.append("%s: %s" % (type(exc).__name__, exc))
    return errors


def _restore_geometry(doc, records, baseline, appdata=None):
    """T-217: non-blocking model notes for the reverted document."""
    try:
        names = [record.get("object") for record in records]
        after = geometry_check.snapshot(doc, names)
        warnings = geometry_check.restored_problems(after, baseline)
    except Exception as exc:
        log_event("restore geometry check unavailable: %s" % exc, appdata)
        return {"checked": [], "warnings": [], "after": None,
                "baseline": baseline}, [], None
    notes = geometry_check.model_notes(warnings)
    return ({"checked": sorted(after), "warnings": warnings, "after": after,
             "baseline": baseline}, notes, geometry_check.note_text(notes))


def restore(study_path, appdata=None, backup_directory=None, doc=None,
            force=False, documents=None, opener=None, steps=None):
    """Restore original parameters of THIS study, study and model together.

    T-217: by default every Apply optimum in the history is unwound in one
    transaction: the OLDEST entry's backup (sha256-verified) is written to
    study.json and every bound value is set to the earliest recorded
    'before'. A pre-restore copy of study.json is taken first. Any failure
    rolls back both and leaves the history untouched; success clears the
    stack and deletes the marker. steps=N (API/tests only) undoes just the
    newest N applies.
    """
    study_path = Path(study_path)
    plan = restore_plan(study_path, appdata, backup_directory, doc=doc,
                        documents=documents, steps=steps)
    entry = plan["target_entry"]
    oldest = plan["oldest"]
    history = plan["history"]
    count = plan["undone"]
    key = plan["key"]
    first_at = oldest.get("applied_at") or "unknown time"
    if plan["study_drift"] and not force:
        message = "restore refused: " + "; ".join(plan["drift"])
        log_event("restore refused key=%s entry=%s undone=%d: drift" % (
            key, first_at, count), appdata)
        raise RestoreDrift(message, plan)
    directory = Path(backup_directory) if backup_directory else backup_dir(appdata)
    original_text = study_path.read_text(encoding="utf-8")
    backup_path = Path(oldest["backup"])
    backup_text = backup_path.read_text(encoding="utf-8")
    expected = oldest.get("backup_sha256") or sha256_file(backup_path)
    pre_restore = _make_backup(study_path, directory, kind="pre-restore")

    target = plan.pop("_doc", None)
    info = dict(plan["document"])
    opened = False
    if target is None and info.get("status") == "closed":
        try:
            target = (opener or _open_document)(info["open_path"])
            opened = target is not None
            if target is None:
                info["status"] = "missing"
                info["reason"] = "could not open %s" % info["open_path"]
        except Exception as exc:
            info["status"] = "missing"
            info["reason"] = "could not open %s: %s: %s" % (
                info["open_path"], type(exc).__name__, exc)
            target = None
        if target is not None:
            info["status"] = "opened"
            info["name"] = getattr(target, "Name", info.get("name"))
            plan["model_parameters"], plan["model_drift"] = _model_rows(
                target, entry)
    records = list((entry.get("model") or {}).get("parameters") or [])
    captured = {}
    if target is not None:
        for record in records:
            captured[id(record)] = _model_value(target, record)

    def fail(reason, model_changed, study_changed=True):
        errors = []
        if study_changed:  # an atomic write that failed left the file intact
            try:
                _atomic_write(study_path, original_text)
            except Exception as exc:
                errors.append("study rollback: %s" % exc)
        if model_changed and target is not None:
            errors.extend("model rollback: " + item for item in
                          _revert_model_to(target, records, captured))
        message = "restore failed; nothing changed: %s" % reason
        if errors:
            message = "restore failed: %s; rollback problems: %s" % (
                reason, "; ".join(errors))
        log_event("restore failed key=%s entry=%s undone=%d backup=%s "
                  "pre_restore=%s forced=%s: %s" % (
                      key, first_at, count, backup_path, pre_restore,
                      bool(force), message), appdata)
        raise ApplyError(message)

    try:
        _atomic_write(study_path, backup_text)
    except Exception as exc:
        fail("study write: %s: %s" % (type(exc).__name__, exc), False,
             study_changed=False)
    after = sha256_file(study_path)
    if after != expected:
        fail("study read-back sha256 %s != backup %s"
             % (after[:12], str(expected)[:12]), False)

    geometry, notes, model_note = None, [], None
    if target is not None:
        try:
            model = _restore_document(target, {"model": {"parameters":
                                                         records}})
        except Exception as exc:
            model = {"ok": False, "reason": "%s: %s" % (type(exc).__name__,
                                                        exc),
                     "parameters": []}
        if model.get("ok") is not True:
            reasons = [str(item.get("error")) for item in
                       model.get("parameters") or [] if item.get("error")]
            recompute = (model.get("recompute") or {}).get("error")
            if recompute:
                reasons.append("recompute: %s" % recompute)
            fail("model revert failed: %s" % ("; ".join(reasons)
                                               or model.get("reason")
                                               or "unknown"), True)
        try:
            target.Modified = True
        except Exception:
            pass
        geometry, notes, model_note = _restore_geometry(
            target, records, oldest.get("geometry_baseline"), appdata)
    else:
        model = {"ok": None, "reason": info.get("reason")
                 or "no document", "document": info.get("name"),
                 "parameters": [],
                 "recompute": {"ok": None, "error": None,
                               "failed_objects": []}}

    remaining = history[:-count]
    marker = marker_path(study_path)
    try:
        if remaining:
            _atomic_write(marker, json.dumps(jsonable(_marker_payload(
                remaining)), indent=2) + "\n")
        elif marker.exists():
            marker.unlink()
    except Exception as exc:
        fail("history update: %s: %s" % (type(exc).__name__, exc),
             target is not None)
    _prune_backups(directory, key,
                   protected=[item.get("backup") for item in remaining])

    if model.get("ok") is True:
        outcome = "study and model restored"
    else:
        outcome = "study restored; model not restored: %s" % (
            model.get("reason") or "no binding record")
    if not remaining and steps is None:
        message = ("Restored original parameters (undid %s since %s): %s"
                   % (applies_text(count), first_at, outcome))
    elif count == 1:
        message = "Reverted apply of %s: %s" % (first_at, outcome)
    else:
        message = "Reverted %s since %s: %s" % (applies_text(count),
                                                first_at, outcome)
    log_event("restore key=%s mode=%s undone=%d entry=%s backup=%s "
              "pre_restore=%s model=%s forced=%s drift=%s remaining=%d" % (
                  key, "original" if steps is None else "steps=%s" % steps,
                  count, first_at, backup_path, pre_restore, model.get("ok"),
                  bool(force), bool(plan["study_drift"]), len(remaining)),
              appdata)
    if model_note:
        log_event("restore " + model_note, appdata)
    plan.pop("history", None)
    return {"restored": str(backup_path), "pre_restore": str(pre_restore),
            "hash_before": plan["current_hash"], "hash_after": after,
            "model": model, "document": info, "opened": opened,
            "forced": bool(force), "study_drift": plan["study_drift"],
            "model_drift": plan["model_drift"],
            "applied_at": plan["applied_at"], "first_applied_at": first_at,
            "undone": count, "optimum_id": plan["optimum_id"],
            "remaining": len(remaining), "parameters": plan["parameters"],
            "geometry": geometry, "model_notes": notes,
            "model_note": model_note, "message": message}


def is_stale(study_path):
    """True when applied_optimum.json no longer matches the study bytes."""
    study_path = Path(study_path)
    marker = marker_path(study_path)
    if not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    # Staleness compares against the optimization basis (hash_before): after
    # Apply the study intentionally differs, so results must be re-run.
    expected = data.get("hash_before")
    if not expected or not study_path.is_file():
        return False
    return sha256_file(study_path) != expected
