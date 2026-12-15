"""Versioned study model (schema optifem/study/v1).

SPECIFICATION 5.1. save/load preserve every field, including unknown ones, so a
study written by a newer tool is never silently downgraded. The schema version
is checked on load and rejected when it is unknown or newer.
"""

import copy
import json
import os
import tempfile
from pathlib import Path

STUDY_SCHEMA = "optifem/study/v1"
DEFAULT_UNITS = {"length": "mm", "force": "N", "stress": "MPa", "mass": "kg"}

LIST_FIELDS = ("parameters", "parts", "loads", "bolts", "constraints")
DICT_FIELDS = ("objective", "solver", "optimization", "output")
REQUIRED_FIELDS = ("schema", "name", "base_document", "units", "parameters",
                   "parts", "materials_file", "loads", "bolts", "contacts",
                   "constraints", "objective", "solver", "optimization", "output")


class StudyError(ValueError):
    """Invalid, unreadable, or unsupported study."""


def empty_study(name="study", base_document="model.FCStd", materials_file="materials.csv"):
    return {
        "schema": STUDY_SCHEMA,
        "name": str(name),
        "base_document": str(base_document),
        "units": dict(DEFAULT_UNITS),
        "parameters": [],
        "parts": [],
        "materials_file": str(materials_file),
        "loads": [],
        "bolts": [],
        "contacts": {"pairs": [], "overrides": []},
        "constraints": [],
        "objective": {},
        "solver": {},
        "optimization": {},
        "output": {},
    }


def validate(study):
    """Return a list of problems; an empty list means the study is usable."""
    if not isinstance(study, dict):
        return ["study must be a JSON object"]
    problems = []
    for key in REQUIRED_FIELDS:
        if key not in study:
            problems.append("missing field %r" % key)
    if problems:
        return problems
    if study["schema"] != STUDY_SCHEMA:
        problems.append("unsupported schema %r (expected %r)"
                        % (study["schema"], STUDY_SCHEMA))
    for key in ("name", "base_document", "materials_file"):
        if not isinstance(study[key], str) or not study[key]:
            problems.append("%s must be a non-empty string" % key)
    if not isinstance(study["units"], dict):
        problems.append("units must be an object")
    else:
        for key, value in DEFAULT_UNITS.items():
            if study["units"].get(key) != value:
                problems.append("units.%s must be %r" % (key, value))
    for key in LIST_FIELDS:
        if not isinstance(study[key], list):
            problems.append("%s must be a list" % key)
    for key in DICT_FIELDS:
        if not isinstance(study[key], dict):
            problems.append("%s must be an object" % key)
    contacts = study["contacts"]
    if not isinstance(contacts, dict) or "pairs" not in contacts or "overrides" not in contacts:
        problems.append("contacts must contain pairs and overrides")
    else:
        for key in ("pairs", "overrides"):
            if not isinstance(contacts[key], list):
                problems.append("contacts.%s must be a list" % key)
    for index, parameter in enumerate(study.get("parameters") or []):
        if not isinstance(parameter, dict):
            problems.append("parameters[%d] must be an object" % index)
            continue
        for key in ("id", "binding", "type"):
            if key not in parameter:
                problems.append("parameters[%d] is missing %r" % (index, key))
    # T-251: parts[].material_axis = {"kind": "global" | "cylinder_axis"} or
    # {"kind": "axis", "direction": [x, y, z]} (core.parts).
    from .parts import axis_problems
    problems.extend(axis_problems(study))
    return problems


def _check_schema(study):
    schema = study.get("schema")
    if schema is None:
        raise StudyError("study has no schema field (expected %r)" % STUDY_SCHEMA)
    if schema == STUDY_SCHEMA:
        return
    if isinstance(schema, str) and schema.startswith("optifem/study/v"):
        try:
            version = int(schema.rsplit("/v", 1)[1])
        except ValueError:
            version = None
        if version is not None and version > int(STUDY_SCHEMA.rsplit("/v", 1)[1]):
            raise StudyError("study schema %r is newer than %r" % (schema, STUDY_SCHEMA))
    raise StudyError("unknown study schema %r (expected %r)" % (schema, STUDY_SCHEMA))


def merge_saved_optimization(path, study):
    """Keep saved limits/stress_source when the in-memory study lacks them.

    T-165: the Study tab rebuilt 'optimization' from its widgets and wrote
    zeros over limits set in Constraints. The file is the authority for a
    block the caller did not carry.
    """
    path = Path(path)
    if not path.is_file():
        return study
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return study
    if not isinstance(existing, dict):
        return study
    saved = (existing.get("optimization") or {})
    current = study.get("optimization")
    current = dict(current) if isinstance(current, dict) else {}
    saved_limits = saved.get("limits") or {}
    limits = current.get("limits")
    if not isinstance(limits, dict) or not limits:
        # Keep the saved block outright when the caller sent none.
        if saved_limits:
            current["limits"] = saved_limits
    else:
        merged = dict(limits)
        for key in ("max_displacement_mm", "max_stress_mpa", "stress_source"):
            if key not in merged and key in saved_limits:
                merged[key] = saved_limits[key]
            elif merged.get(key) in (None, 0, 0.0) and saved_limits.get(key):
                merged[key] = saved_limits[key]
        current["limits"] = merged
    for key, value in saved.items():
        # Every saved subkey the caller did not carry survives, selection
        # included (T-211: the Run-tab selection was dropped here).
        if key == "limits" or key in current:
            continue
        current[key] = value
    if current:
        study["optimization"] = current
    return study


def read_existing(path):
    """The study dict on disk, None when there is no file.

    T-211 (G-063): a file that exists but cannot be parsed raises instead of
    reading as "no study", so no writer rebuilds it from a form and writes
    optimization {} over the saved limits.
    """
    path = Path(path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StudyError("%s exists but cannot be read (%s); not saved, so "
                         "optimization and other blocks are not lost. Fix or "
                         "restore the file, then save again." % (path, exc))
    if not isinstance(data, dict):
        raise StudyError("%s exists but is not a JSON object; not saved." % path)
    return data


def atomic_write_text(path, text):
    """Write via a temp file in the same folder + fsync + os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent),
        prefix=".optifem-study-", suffix=".tmp", delete=False)
    temp = Path(handle.name)
    try:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.replace(str(temp), str(path))
    except BaseException:
        try:
            handle.close()
        except Exception:
            pass
        try:
            temp.unlink()
        except OSError:
            pass
        raise
    return path


def update_file(path, change):
    """Read the study on disk, apply change(study) -> study, write atomically.

    The merging writer for single-block edits (Constraints limits, Run-tab
    selection): everything the change does not touch stays as on disk.
    """
    path = Path(path)
    existing = read_existing(path)
    if existing is None:
        raise StudyError("%s does not exist" % path)
    updated = change(existing)
    atomic_write_text(path, json.dumps(updated, indent=2) + chr(10))
    return path


def save(path, study):
    """Merge into the study on disk; keys the caller lacks keep their file value."""
    path = Path(path)
    existing = read_existing(path)
    study = merge_saved_optimization(path, study)
    if existing is not None:
        for key, value in existing.items():
            # couplings (null included), parts, unknown keys (T-165/T-205).
            if key not in study:
                study[key] = copy.deepcopy(value)
    problems = validate(study)
    if problems:
        raise StudyError("; ".join(problems))
    atomic_write_text(path, json.dumps(study, indent=2, sort_keys=True) + "\n")
    return path


def load(path):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StudyError("cannot read %s: %s" % (path, exc))
    try:
        study = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StudyError("%s is not valid JSON: %s (line %d column %d)"
                         % (path, exc.msg, exc.lineno, exc.colno))
    if not isinstance(study, dict):
        raise StudyError("%s must contain a JSON object" % path)
    _check_schema(study)
    problems = validate(study)
    if problems:
        raise StudyError("%s: %s" % (path, "; ".join(problems)))
    return study


__all__ = ["merge_saved_optimization", "read_existing", "atomic_write_text",
           "update_file", "STUDY_SCHEMA", "DEFAULT_UNITS", "StudyError", "empty_study",
           "validate", "save", "load"]
