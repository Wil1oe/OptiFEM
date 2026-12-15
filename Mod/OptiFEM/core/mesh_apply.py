"""T-222 (F-02): write study["mesh"] safely, and revert it to the default.

Only the top-level "mesh" member of study.json changes. The file is edited
as text, so every other byte -- nulls, unknown keys, "couplings": null, fixed
parameters, formatting and key order -- stays exactly as it was:

  1. strict read (unreadable JSON is an error, never "no study");
  2. a per-study tagged backup in <appdata>/OptiFEM/backups (the Apply
     optimum helpers and retention, T-211/T-215; apply history backups are
     never pruned);
  3. splice the member, atomic write;
  4. re-read and verify: the parsed mesh is the requested one and the file
     with the mesh member removed is byte-identical to the original with it
     removed; on any mismatch the original bytes are written back;
  5. a line in <appdata>/OptiFEM/logs/mesh-settings.log.

When the workdir holds results computed with another mesh, the write needs
an explicit acknowledgement (the re-run warning).

Headless and FreeCAD-free.
"""

import hashlib
import json
import time
from pathlib import Path

from OptiFEM.core import apply_optimum, mesh_settings

KEY = "mesh"
MIN_SIZE_MM = 0.5
MAX_SIZE_MM = 50.0
BACKUP_KIND = "mesh"


class MeshApplyError(ValueError):
    """The mesh could not be written; study.json is unchanged."""


class MeshApplyBlocked(MeshApplyError):
    """Results would go stale and the operator has not acknowledged it."""

    def __init__(self, message, staleness=None):
        super().__init__(message)
        self.staleness = staleness or {}


# ------------------------------------------------------------- logging
def log_path(appdata=None):
    return apply_optimum.log_path(appdata).parent / "mesh-settings.log"


def log_event(message, appdata=None):
    path = log_path(appdata)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("%s %s\n" % (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message))
    except OSError:
        return None
    return path


# --------------------------------------------------------- JSON splicing
_WS = " \t\r\n"


def _skip_ws(text, pos):
    while pos < len(text) and text[pos] in _WS:
        pos += 1
    return pos


def _skip_string(text, pos):
    if text[pos] != '"':
        raise MeshApplyError("study.json: expected a string at offset %d" % pos)
    pos += 1
    while pos < len(text):
        char = text[pos]
        if char == "\\":
            pos += 2
            continue
        if char == '"':
            return pos + 1
        pos += 1
    raise MeshApplyError("study.json: unterminated string")


def _skip_value(text, pos):
    char = text[pos]
    if char == '"':
        return _skip_string(text, pos)
    if char in "{[":
        depth = 0
        while pos < len(text):
            char = text[pos]
            if char == '"':
                pos = _skip_string(text, pos)
                continue
            if char in "{[":
                depth += 1
            elif char in "}]":
                depth -= 1
                if depth == 0:
                    return pos + 1
            pos += 1
        raise MeshApplyError("study.json: unbalanced brackets")
    while pos < len(text) and text[pos] not in ",}]" + _WS:
        pos += 1
    return pos


def members(text):
    """Top-level members: [{key, key_start, value_start, value_end}], close."""
    pos = _skip_ws(text, 0)
    if pos >= len(text) or text[pos] != "{":
        raise MeshApplyError("study.json is not a JSON object")
    pos += 1
    found = []
    while True:
        pos = _skip_ws(text, pos)
        if pos >= len(text):
            raise MeshApplyError("study.json: unexpected end")
        if text[pos] == "}":
            return found, pos
        key_start = pos
        key_end = _skip_string(text, pos)
        key = json.loads(text[key_start:key_end])
        pos = _skip_ws(text, key_end)
        if text[pos] != ":":
            raise MeshApplyError("study.json: expected ':' at offset %d" % pos)
        value_start = _skip_ws(text, pos + 1)
        value_end = _skip_value(text, value_start)
        found.append({"key": key, "key_start": key_start,
                      "value_start": value_start, "value_end": value_end})
        pos = _skip_ws(text, value_end)
        if text[pos] == ",":
            pos += 1
            continue
        if text[pos] == "}":
            return found, pos
        raise MeshApplyError("study.json: expected ',' or '}' at offset %d" % pos)


def _line_indent(text, pos):
    start = text.rfind("\n", 0, pos) + 1
    prefix = text[start:pos]
    return prefix if not prefix.strip() else ""


def _render(mesh, text, found):
    """The mesh value in the file's own style (indent, key order)."""
    keys = [item["key"] for item in found]
    ordered = sorted(mesh) if keys == sorted(keys) else ["size", "order"]
    value = {key: mesh[key] for key in ordered if key in mesh}
    if "\n" not in text.strip():
        return json.dumps(value)
    indent = _line_indent(text, found[0]["key_start"]) if found else "  "
    step = len(indent) or 2
    rendered = json.dumps(value, indent=step)
    return rendered.replace("\n", "\n" + indent)


def _remove_member(text, found, index):
    item = found[index]
    if index + 1 < len(found):
        return text[:item["key_start"]] + text[found[index + 1]["key_start"]:]
    if index > 0:
        return text[:found[index - 1]["value_end"]] + text[item["value_end"]:]
    return text[:item["key_start"]] + text[item["value_end"]:]


def without_mesh(text):
    """The text with the top-level mesh member removed (for verification)."""
    found, _close = members(text)
    for index, item in enumerate(found):
        if item["key"] == KEY:
            return _remove_member(text, found, index)
    return text


def splice(text, mesh):
    """New text with study['mesh'] set to `mesh` (None removes the member)."""
    found, close = members(text)
    indexes = [index for index, item in enumerate(found) if item["key"] == KEY]
    if len(indexes) > 1:
        raise MeshApplyError("study.json has %d top-level mesh keys" % len(indexes))
    if mesh is None:
        return _remove_member(text, found, indexes[0]) if indexes else text
    rendered = _render(mesh, text, found)
    if indexes:
        item = found[indexes[0]]
        return text[:item["value_start"]] + rendered + text[item["value_end"]:]
    member = '"%s": %s' % (KEY, rendered)
    if not found:
        return text[:close] + member + text[close:]
    keys = [item["key"] for item in found]
    single_line = "\n" not in text.strip()
    if keys == sorted(keys):
        later = [index for index, key in enumerate(keys) if key > KEY]
        if later:
            target = found[later[0]]
            if single_line:
                separator = ", "
            else:
                separator = ",\n" + _line_indent(text, target["key_start"])
            return (text[:target["key_start"]] + member + separator
                    + text[target["key_start"]:])
    last = found[-1]
    if single_line:
        separator = ", "
    else:
        separator = ",\n" + _line_indent(text, last["key_start"])
    return text[:last["value_end"]] + separator + member + text[last["value_end"]:]


# --------------------------------------------------------------- helpers
def _sha(data):
    return hashlib.sha256(data).hexdigest()


def validate_mesh(mesh):
    """Normalised {size, order} or MeshApplyError."""
    if not isinstance(mesh, dict):
        raise MeshApplyError("mesh must be {size, order}")
    try:
        size = float(mesh.get("size"))
    except (TypeError, ValueError):
        raise MeshApplyError("mesh size must be a number")
    if not (MIN_SIZE_MM <= size <= MAX_SIZE_MM):
        raise MeshApplyError("mesh size %g mm is outside %g-%g mm"
                             % (size, MIN_SIZE_MM, MAX_SIZE_MM))
    try:
        order = int(mesh.get("order"))
    except (TypeError, ValueError):
        raise MeshApplyError("mesh order must be 1 or 2")
    if order not in mesh_settings.ORDERS:
        raise MeshApplyError("mesh order must be 1 or 2, not %r" % order)
    size = round(size, 6)
    if size == int(size):
        size = float(int(size))
    return {"size": size, "order": order}


def _read_study(path):
    path = Path(path)
    if not path.is_file():
        raise MeshApplyError("study not found: %s" % path)
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
        study = json.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        raise MeshApplyError("study.json is unreadable (%s); nothing written" % exc)
    if not isinstance(study, dict):
        raise MeshApplyError("study.json is not a JSON object; nothing written")
    return data, text, study


def _write_study(path, text):
    """Atomic write (patched by the failure-injection tests)."""
    apply_optimum._atomic_write(path, text)


def _verify(path, original_text, expected_mesh):
    written = Path(path).read_bytes().decode("utf-8")
    study = json.loads(written)
    if expected_mesh is None:
        if KEY in study:
            raise MeshApplyError("verify: mesh key still present")
    elif mesh_settings.normalise(study.get(KEY)) != mesh_settings.normalise(expected_mesh):
        raise MeshApplyError("verify: mesh reads back as %r" % study.get(KEY))
    if without_mesh(written) != without_mesh(original_text):
        raise MeshApplyError("verify: bytes outside the mesh key changed")
    original = json.loads(original_text)
    original.pop(KEY, None)
    check = dict(study)
    check.pop(KEY, None)
    if list(check) != list(original) or check != original:
        raise MeshApplyError("verify: keys or values outside mesh changed")
    return study


def _protected_backups(study_path):
    try:
        entries = apply_optimum.load_history(study_path)[0]
    except Exception:
        entries = []
    return [item.get("backup") for item in entries]


def plan(study_path, mesh, workdir=None):
    """What an apply would do: from/to mesh, staleness, no-op flag."""
    _data, _text, study = _read_study(study_path)
    target = validate_mesh(mesh) if mesh is not None else None
    current_key = mesh_settings.study_mesh(study)
    new_study = dict(study)
    if target is None:
        new_study.pop(KEY, None)
    else:
        new_study[KEY] = target
    before = mesh_settings.effective_mesh(study, use_override=False)
    after = mesh_settings.effective_mesh(new_study, use_override=False)
    noop = (target is None and current_key is None) or (
        target is not None and current_key is not None
        and mesh_settings.signature(current_key) == mesh_settings.signature(target)
        and KEY in study)
    stale = mesh_settings.staleness(new_study, workdir, use_override=False)
    return {"study": str(study_path), "from": before, "to": after,
            "verify_mesh": mesh_settings.verify_mesh(new_study, use_override=False),
            "target": target, "revert": target is None, "noop": bool(noop),
            "staleness": stale,
            "needs_ack": bool(stale.get("stale")) and not noop,
            "message": stale.get("message") or ""}


def apply(study_path, mesh, workdir=None, acknowledge=False, appdata=None,
          backup_directory=None):
    """Write study['mesh'] = mesh (None reverts to the default by removing it).

    Returns {changed, backup, before, after, from, to, log, staleness}.
    Raises MeshApplyBlocked without acknowledgement when results go stale,
    MeshApplyError for every other refusal or a failed verify (rolled back).
    """
    study_path = Path(study_path)
    details = plan(study_path, mesh, workdir)
    action = "revert to default" if details["revert"] else "apply"
    if details["noop"]:
        return dict(details, changed=False, backup=None, log=None)
    if details["needs_ack"] and not acknowledge:
        log_event("refused %s %s: %s (not acknowledged)"
                  % (action, mesh_settings.text(details["to"]),
                     details["message"]), appdata)
        raise MeshApplyBlocked(details["message"], details["staleness"])
    original, original_text, _study = _read_study(study_path)
    new_text = splice(original_text, details["target"])
    directory = (Path(backup_directory) if backup_directory
                 else apply_optimum.backup_dir(appdata))
    backup = apply_optimum._make_backup(study_path, directory, kind=BACKUP_KIND)
    if Path(backup).read_bytes() != original:
        raise MeshApplyError("backup %s does not match study.json; nothing written"
                             % backup)
    try:
        _write_study(study_path, new_text)
        _verify(study_path, original_text, details["target"])
    except Exception as exc:
        try:
            _write_study(study_path, original_text)
        except Exception:
            Path(study_path).write_bytes(original)
        if Path(study_path).read_bytes() != original:
            Path(study_path).write_bytes(original)
        log_event("%s %s failed, rolled back: %s"
                  % (action, mesh_settings.text(details["to"]), exc), appdata)
        raise MeshApplyError("mesh %s failed; study.json restored from memory "
                             "(backup %s): %s" % (action, backup, exc))
    after = Path(study_path).read_bytes()
    try:
        apply_optimum._prune_backups(directory, apply_optimum.study_key(study_path),
                                     protected=_protected_backups(study_path))
    except Exception:
        pass
    path = log_event("%s study=%s mesh %s -> %s backup=%s sha %s -> %s%s"
                     % (action, study_path, mesh_settings.text(details["from"]),
                        mesh_settings.text(details["to"]), backup,
                        _sha(original)[:12], _sha(after)[:12],
                        (" ack: " + details["message"]) if details["needs_ack"] else ""),
                     appdata)
    return dict(details, changed=True, backup=str(backup),
                before=_sha(original), after=_sha(after),
                log=str(path) if path else None, acknowledged=bool(acknowledge))


def revert_to_default(study_path, workdir=None, acknowledge=False, appdata=None,
                      backup_directory=None):
    """Remove study['mesh'] (default 8 mm, order 1) with the same safety path."""
    return apply(study_path, None, workdir=workdir, acknowledge=acknowledge,
                 appdata=appdata, backup_directory=backup_directory)


__all__ = ["MeshApplyError", "MeshApplyBlocked", "apply", "revert_to_default",
           "plan", "splice", "without_mesh", "members", "validate_mesh",
           "log_path"]
