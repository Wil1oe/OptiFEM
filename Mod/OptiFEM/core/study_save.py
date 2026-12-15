"""T-200: save the Study tab by merging into the study on disk.

The tab used to rebuild the document from its widgets, which dropped
parameters[].value and every block the form does not render. This module
loads the file, overlays only what the tab owns, writes atomically, then
re-reads and compares values and the unknown-field set before keeping the
write.
"""

import copy
import json
import os
import tempfile
from pathlib import Path

try:
    from . import study as study_mod
except ImportError:  # pragma: no cover - direct script import
    import study as study_mod

PRESERVED = ("optimization", "couplings", "parts", "loads", "bolts",
             "contacts", "materials_file", "constraints", "objective",
             "solver", "output")


class SaveVerificationError(RuntimeError):
    """The written file does not match the merged study."""


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _same_value(left, right):
    if _blank(left) and _blank(right):
        return True
    try:
        return abs(float(left) - float(right)) <= 1e-9
    except (TypeError, ValueError):
        return left == right


def _read(path):
    path = Path(path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def merge_study(existing, state, parameters, parts=None, loads=None,
                contacts=None):
    """Return (merged, written, skipped); never rebuilds rendered blocks."""
    if isinstance(existing, dict):
        study = copy.deepcopy(existing)
    else:
        study = study_mod.empty_study(getattr(state, "name", "study"),
                                      getattr(state, "base_document",
                                               "model.FCStd"))
    study.setdefault("schema", study_mod.STUDY_SCHEMA)
    study["name"] = str(getattr(state, "name", study.get("name", "study")))
    study["base_document"] = str(getattr(state, "base_document",
                                         study.get("base_document", "")))
    if not isinstance(study.get("units"), dict) or not study.get("units"):
        study["units"] = dict(study_mod.DEFAULT_UNITS)
    ui = study.get("ui")
    ui = dict(ui) if isinstance(ui, dict) else {}
    resolved = getattr(state, "resolved_working_dir", None)
    if callable(resolved):
        ui["working_dir"] = resolved()
    else:
        wd = str(getattr(state, "working_dir", "") or "").strip()
        base = str(getattr(state, "base_document", "") or "").strip()
        base_dir = os.path.dirname(os.path.abspath(base)) if base \
            else os.getcwd()
        ui["working_dir"] = base_dir if wd in ("", ".", "./") \
            else os.path.abspath(wd)
    ui["seed"] = int(getattr(state, "seed", ui.get("seed", 0)) or 0)
    study["ui"] = ui

    old_parameters = study.get("parameters")
    old_parameters = old_parameters if isinstance(old_parameters, list) else []
    merged_params = []
    written, skipped = [], []
    skipped_fixed, skipped_blank = [], []
    for index, row in enumerate(parameters or []):
        row = dict(row or {})
        base = old_parameters[index] if index < len(old_parameters) \
            and isinstance(old_parameters[index], dict) else {}
        name = (row.get("id") or row.get("name") or base.get("id")
                or base.get("name") or "parameters[%d]" % index)
        if bool(row.get("fixed")) or bool(base.get("fixed")):
            # Fixed parameters are not variable: keep the file entry exactly
            # as it is and never create a missing one.
            if base:
                merged_params.append(copy.deepcopy(base))
            skipped_fixed.append(name)
            skipped.append("%s: fixed; not written" % name)
            continue
        merged = copy.deepcopy(base)
        for key, value in row.items():
            if key == "value":
                continue
            merged[key] = copy.deepcopy(value)
        if "value" in row:
            value = row.get("value")
            if _blank(value):
                skipped_blank.append(name)
                if "value" in merged and not _blank(merged.get("value")):
                    skipped.append("%s: blank value; kept file value" % name)
                else:
                    skipped.append("%s: blank value; no value written" % name)
            else:
                merged["value"] = value
                written.append(name)
        elif "value" in merged:
            skipped_blank.append(name)
            skipped.append("%s: no widget value; file value kept" % name)
        else:
            skipped_blank.append(name)
            skipped.append("%s: no widget value; no file value" % name)
        merged_params.append(merged)
    study["parameters"] = merged_params

    defaults = study_mod.empty_study()
    for key in PRESERVED:
        if isinstance(existing, dict) and key in existing:
            # Kept exactly as on disk, null included (T-205).
            study[key] = copy.deepcopy(existing[key])
        elif key not in study and key in defaults:
            # Never invent a key the empty study lacks ('couplings'): that
            # wrote "couplings": null and crashed build_space (G-058).
            study[key] = copy.deepcopy(defaults[key])
    if isinstance(existing, dict) and isinstance(existing.get("parts"), list):
        study["parts"] = copy.deepcopy(existing["parts"])
    elif parts is not None:
        study["parts"] = copy.deepcopy(list(parts))
    if isinstance(existing, dict) and isinstance(existing.get("loads"), list):
        study["loads"] = copy.deepcopy(existing["loads"])
    elif loads is not None:
        study["loads"] = copy.deepcopy(list(loads))
    if isinstance(existing, dict) and isinstance(existing.get("contacts"), dict):
        study["contacts"] = copy.deepcopy(existing["contacts"])
    elif contacts is not None:
        study["contacts"] = copy.deepcopy(contacts)
    return study, written, skipped, skipped_fixed, skipped_blank


def _atomic_write(path, text):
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


def verify(path, expected):
    """Compare every parameter value and the unknown-field set."""
    actual = _read(path)
    if actual is None:
        raise SaveVerificationError("save verification failed: file unreadable")
    expected_params = expected.get("parameters") or []
    actual_params = actual.get("parameters") or []
    if len(expected_params) != len(actual_params):
        raise SaveVerificationError(
            "save verification failed: parameters length")
    for index, wanted in enumerate(expected_params):
        got = actual_params[index]
        field = "parameters[%d].value" % index
        if "value" in wanted:
            if not _same_value(wanted.get("value"), got.get("value")):
                raise SaveVerificationError(
                    "save verification failed: %s" % field)
        elif "value" in got:
            raise SaveVerificationError(
                "save verification failed: %s (unexpected)" % field)
        extra = set(got) ^ set(wanted)
        if extra:
            raise SaveVerificationError(
                "save verification failed: parameters[%d].%s"
                % (index, sorted(extra)[0]))
    if set(actual) ^ set(expected):
        raise SaveVerificationError(
            "save verification failed: %s" % sorted(set(actual) ^ set(expected))[0])
    return actual


def save_merged(path, state, parameters, parts=None, loads=None,
                contacts=None):
    """Merge, write atomically, verify, and roll back on any mismatch."""
    target = Path(path)
    # T-211 (G-063): an unreadable file is an error, never "no study": the
    # rebuild from empty_study wrote optimization {} over the saved limits.
    existing = study_mod.read_existing(target)
    original = target.read_bytes() if target.is_file() else None
    merged, written, skipped, skipped_fixed, skipped_blank = merge_study(
        existing, state, parameters, parts=parts, loads=loads,
        contacts=contacts)
    problems = study_mod.validate(merged)
    if problems:
        raise study_mod.StudyError("; ".join(problems))
    text = json.dumps(merged, indent=2, sort_keys=True) + "\n"
    try:
        _atomic_write(target, text)
        verify(target, merged)
    except Exception:
        if original is None:
            try:
                target.unlink()
            except OSError:
                pass
        else:
            _atomic_write(target, original.decode("utf-8"))
        raise
    log = target.parent / "study-save.log"
    try:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write("%s path=%s written=%s skipped_fixed=%s "
                         "skipped_blank=%s details=%s\n" % (
                __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ",
                                            __import__("time").gmtime()),
                target, ",".join(written) or "-",
                ",".join(skipped_fixed) or "-",
                ",".join(skipped_blank) or "-",
                " | ".join(skipped) or "-"))
    except OSError:
        log = None
    return {"path": str(target), "written": written, "skipped": skipped,
            "skipped_fixed": skipped_fixed, "skipped_blank": skipped_blank,
            "study": merged, "log": str(log) if log else None}
