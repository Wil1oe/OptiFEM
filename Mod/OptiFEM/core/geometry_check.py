"""T-199: geometry validation for an applied optimum.

The apply path asks this module three questions before it claims success:
does the ring cross-section make sense (pre-flight), did the touched sketches
solve, and are their shapes valid? Console output is captured so the report
can show a sanitized warning instead of a raw TopoShapeExpansion line.
"""

import contextlib
import re

OD_PATTERN = re.compile(
    r"(^|[^a-z0-9])(od|outer[ _-]?diam(eter)?|diam(eter)?|dia)([^a-z0-9]|$)",
    re.IGNORECASE)
WALL_PATTERN = re.compile(r"(wall|thickness|thk|skin)", re.IGNORECASE)
UNIT_TO_MM = {"mm": 1.0, "cm": 10.0, "m": 1000.0,
              "in": 25.4, "ft": 304.8}
RAW_PREFIX = re.compile(r"^[^\s:]+\.(?:cpp|h|hpp|cxx|py)\(\d+\):\s*")


def _text(parameter):
    if not isinstance(parameter, dict):
        return ""
    parts = []
    for key in ("id", "name", "label", "label2"):
        value = parameter.get(key)
        if value:
            parts.append(str(value))
    return " ".join(parts)


def _number(value, unit):
    factor = UNIT_TO_MM.get(str(unit or "").lower())
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if factor is None:
        return number
    return number * factor


def ring_pair(study, rows=None):
    """(outer parameter, wall parameter, row values) derived from the study."""
    values = {}
    for row in rows or []:
        if row.get("selected", True):
            values[str(row.get("parameter"))] = row.get("optimum")
    outer = wall = None
    for parameter in study.get("parameters") or []:
        text = _text(parameter)
        if not text:
            continue
        if outer is None and OD_PATTERN.search(text):
            outer = parameter
        elif wall is None and WALL_PATTERN.search(text):
            wall = parameter
    if outer is None or wall is None:
        return None
    return outer, wall, values


def preflight_ring(study, rows=None):
    """Problems with an outer-diameter / wall-thickness pair, or []."""
    pair = ring_pair(study, rows)
    if not pair:
        return []
    outer, wall, values = pair

    def value_of(parameter):
        name = str(parameter.get("id") or parameter.get("name"))
        if name in values and values[name] is not None:
            return values[name]
        return parameter.get("value")

    outer_value = value_of(outer)
    wall_value = value_of(wall)
    outer_mm = _number(outer_value, outer.get("unit"))
    wall_mm = _number(wall_value, wall.get("unit"))
    if outer_mm is None or wall_mm is None:
        return []
    if outer_mm <= 0:
        return ["outer diameter %s=%s must be positive"
                % (outer.get("id") or outer.get("name"), outer_value)]
    if wall_mm <= 0:
        return ["wall thickness %s=%s must be positive"
                % (wall.get("id") or wall.get("name"), wall_value)]
    if wall_mm >= outer_mm / 2.0:
        return ["invalid ring cross-section: %s=%s mm, %s=%s mm; wall "
                "thickness must be less than outer diameter / 2 (%.6g mm)"
                % (outer.get("id") or outer.get("name"), "%.6g" % outer_mm,
                   wall.get("id") or wall.get("name"), "%.6g" % wall_mm,
                   outer_mm / 2.0)]
    return []


def sanitize_message(message):
    """Drop the source file/line prefix and summarize TopoShapeExpansion."""
    text = str(message or "").strip()
    text = RAW_PREFIX.sub("", text)
    if "TopoShapeExpansion" in text:
        tail = text.split(":", 1)[-1].strip() if ":" in text else text
        return "makeElementFace: %s" % tail if "makeElementFace" not in tail \
            else tail
    return text


def console_warnings(lines, objects=None):
    """Sanitized {object, message} entries from captured console lines."""
    warnings = []
    names = [name for name in (objects or []) if name]
    for line in lines or []:
        text = str(line).strip()
        if not text:
            continue
        lowered = text.lower()
        if not any(token in lowered for token in
                   ("invalid", "warn", "error", "fail", "conflict",
                    "redundant", "toposhape")):
            continue
        message = sanitize_message(text)
        target = names[0] if len(names) == 1 else (names[0] if names else None)
        warnings.append({"object": target or "model", "message": message})
    return warnings


PROGRESS_LINE = re.compile(r"^\(?\s*\d+\s*%\)?$")


def _flush_c_stdio():
    """Flush Python's and the C library's stdio buffers (FreeCAD's console
    observer writes through C stdio)."""
    import sys
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    try:
        import ctypes
        ctypes.CDLL(None).fflush(None)
    except Exception:
        pass


class ConsoleCapture:
    """Collect FreeCAD console messages drained by the apply step.

    G-097 (T-249): FreeCAD 1.1 removed FreeCAD.Console.AddObserver (the
    Python observer API): the old observer raised AttributeError, the error
    was swallowed, and nothing was ever captured. Modes, in order:

    - 'observer': FreeCAD < 1.1 with Console.AddObserver;
    - 'fd': FreeCAD's own 'Console' observer (the one that prints to the
      terminal) is enabled for warnings/errors for the duration and the
      process' stdout/stderr file descriptors are captured; what was
      captured is written back to the terminal afterwards;
    - None ('unavailable'): no FreeCAD, or no 'Console' observer to read.

    `available` says whether lines can be trusted to contain the console.
    """

    STATUS_TYPES = ("Wrn", "Err")

    def __init__(self):
        self.lines = []
        self.mode = None
        self._observer = None
        self._fds = None
        self._status = None

    @property
    def available(self):
        return self.mode is not None

    def add(self, text):
        for line in re.split(r"[\r\n]+", str(text or "")):
            line = line.strip()
            if line and not PROGRESS_LINE.match(line) and line != "Recompute......":
                self.lines.append(line)

    def __enter__(self):
        try:
            import FreeCAD  # type: ignore
        except Exception:
            return self
        console = getattr(FreeCAD, "Console", None)
        if console is None:
            return self
        if hasattr(console, "AddObserver"):
            return self._enter_observer(console)
        return self._enter_fd(console)

    def _enter_observer(self, console):
        observer = self

        class _Observer:
            def PrintMessage(self, text):
                observer.add(text)

            def PrintWarning(self, text):
                observer.add(text)

            def PrintError(self, text):
                observer.add(text)

            def PrintLog(self, text):
                observer.add(text)

            # FreeCAD 0.19-1.0 observers are called by these names.
            Message = PrintMessage
            Warning = PrintWarning
            Error = PrintError
            Log = PrintLog

        self._observer = _Observer()
        try:
            console.AddObserver(self._observer)
            self.mode = "observer"
        except Exception:
            self._observer = None
        return self

    def _enter_fd(self, console):
        import os
        import tempfile
        try:
            status = {kind: console.GetStatus("Console", kind)
                      for kind in self.STATUS_TYPES}
        except Exception:
            return self
        if any(value is None for value in status.values()):
            return self  # no 'Console' observer in this FreeCAD
        try:
            for kind in self.STATUS_TYPES:
                console.SetStatus("Console", kind, True)
        except Exception:
            pass
        self._status = status
        _flush_c_stdio()
        saved = {}
        try:
            for fd in (1, 2):
                handle = tempfile.TemporaryFile()
                saved[fd] = (os.dup(fd), handle)
                os.dup2(handle.fileno(), fd)
        except OSError:
            self._restore_fds(saved)
            self._restore_status(console)
            return self
        self._fds = saved
        self.mode = "fd"
        return self

    def _restore_fds(self, saved):
        import os
        captured = []
        for fd, (original, handle) in saved.items():
            try:
                os.dup2(original, fd)
            except OSError:
                pass
            try:
                handle.seek(0)
                data = handle.read()
            except Exception:
                data = b""
            finally:
                handle.close()
            if data:
                captured.append(data.decode("utf-8", "replace"))
                try:  # give the terminal its output back
                    os.write(fd, data)
                except OSError:
                    pass
            try:
                os.close(original)
            except OSError:
                pass
        return captured

    def _restore_status(self, console):
        for kind, value in (self._status or {}).items():
            try:
                console.SetStatus("Console", kind, bool(value))
            except Exception:
                pass
        self._status = None

    def __exit__(self, exc_type, exc, tb):
        try:
            import FreeCAD  # type: ignore
            console = FreeCAD.Console
        except Exception:
            console = None
        if self.mode == "observer":
            try:
                console.RemoveObserver(self._observer)
            except Exception:
                pass
            self._observer = None
        elif self.mode == "fd":
            _flush_c_stdio()
            for text in self._restore_fds(self._fds or {}):
                self.add(text)
            self._fds = None
            if console is not None:
                self._restore_status(console)
        return False


def console_baseline(doc, names):
    """G-097: console lines of a recompute of the UNCHANGED touched objects.

    The bamboo-joint model prints 'makeElementFace: resulting face is
    invalid' on every recompute of Pad001, so the console rule is
    baseline-relative: only makeElementFace lines beyond this baseline block.
    Returns None (no baseline; the absolute rule applies) when the console
    cannot be captured here or there is no document."""
    if doc is None:
        return None
    capture = ConsoleCapture()
    with capture as active:
        if not getattr(active, "available", False):
            return None
        for name in names or []:
            try:
                obj = doc.getObject(name) if name else None
                if obj is not None:
                    obj.touch()
            except Exception:
                pass
        try:
            doc.recompute()
        except Exception:
            pass
    return list(capture.lines)


def _solid_count(shape):
    """Number of solids, or None when the shape does not say."""
    solids = getattr(shape, "Solids", None)
    if solids is None:
        return None
    try:
        return len(solids)
    except TypeError:
        return None


def _shape_problem(obj):
    """Absolute check used when no baseline exists (legacy callers).

    T-216: Volume is only meaningful for shapes with solids; wire-only or
    face-only shapes (sketches, datums, ShapeBinders) are never checked for
    Volume.
    """
    shape = getattr(obj, "Shape", None)
    if shape is None:
        return None
    validity = getattr(shape, "isValid", None)
    if callable(validity):
        try:
            if not validity():
                return "shape is invalid"
        except Exception:
            pass
    if not _solid_count(shape):
        return None
    volume = getattr(shape, "Volume", None)
    if volume is not None:
        try:
            if float(volume) <= 0:
                return "shape volume is not positive (%s)" % volume
        except (TypeError, ValueError):
            pass
    return None


def _state_error(obj):
    """True when the object is in an error/invalid recompute state."""
    state = getattr(obj, "State", None)
    if isinstance(state, str):
        state = [state]
    try:
        for item in state or []:
            text = str(item)
            if "Invalid" in text or "Error" in text:
                return True
    except TypeError:
        pass
    # DocumentObject.isValid() (not Shape.isValid()) reports recompute errors.
    check = getattr(obj, "isValid", None)
    if callable(check):
        try:
            return not bool(check())
        except Exception:
            return False
    return False


def _text_or_none(value):
    return value if isinstance(value, str) and value else None


def _parent_body(obj):
    """(Name, Label) of the PartDesign Body that owns obj, else (None, None).

    T-217: used only to word the pre-existing model note.
    """
    if _text_or_none(getattr(obj, "TypeId", None)) == "PartDesign::Body":
        return (_text_or_none(getattr(obj, "Name", None)),
                _text_or_none(getattr(obj, "Label", None)))
    body = None
    getter = getattr(obj, "getParentGeoFeatureGroup", None)
    if callable(getter):
        try:
            body = getter()
        except Exception:
            body = None
    if body is None:
        try:
            for item in getattr(obj, "InList", None) or []:
                if getattr(item, "TypeId", None) == "PartDesign::Body":
                    body = item
                    break
        except TypeError:
            body = None
    if body is None or getattr(body, "TypeId", None) != "PartDesign::Body":
        return None, None
    return (_text_or_none(getattr(body, "Name", None)),
            _text_or_none(getattr(body, "Label", None)))


def describe_object(obj):
    """Per-object record used for the before/after comparison."""
    shape = getattr(obj, "Shape", None)
    body, body_label = _parent_body(obj)
    record = {"name": getattr(obj, "Name", None),
              "label": _text_or_none(getattr(obj, "Label", None)),
              "body": body, "body_label": body_label,
              "type": getattr(obj, "TypeId", None),
              "has_shape": shape is not None,
              "shape_valid": None, "solids": None, "volume": None,
              "state_error": _state_error(obj)}
    if shape is None:
        return record
    validity = getattr(shape, "isValid", None)
    if callable(validity):
        try:
            record["shape_valid"] = bool(validity())
        except Exception:
            record["shape_valid"] = None
    record["solids"] = _solid_count(shape)
    try:
        volume = getattr(shape, "Volume", None)
        record["volume"] = None if volume is None else float(volume)
    except Exception:
        record["volume"] = None
    return record


def _dependents(obj):
    """Objects that depend on obj (InListRecursive, else InList)."""
    for attribute in ("InListRecursive", "InList"):
        try:
            items = getattr(obj, attribute, None)
        except Exception:
            items = None
        if items:
            try:
                return list(items)
            except TypeError:
                return []
    return []


def snapshot(doc, names):
    """T-216 baseline: state of the touched objects and their dependents.

    Taken before the apply writes anything. Returns {name: record} for every
    touched object and every dependent that has a Shape.
    """
    result = {}
    if doc is None:
        return result
    for name in names or []:
        if not name or name in result:
            continue
        try:
            obj = doc.getObject(name)
        except Exception:
            obj = None
        if obj is None:
            continue
        result[name] = describe_object(obj)
        for dependent in _dependents(obj):
            other = getattr(dependent, "Name", None)
            if not other or other in result:
                continue
            if getattr(dependent, "Shape", None) is None:
                continue
            result[other] = describe_object(dependent)
    return result


def _regression(before, after):
    """(blocking problem or None, pre-existing problem or None)."""
    blocking = None
    pre_existing = []
    if before.get("state_error"):
        if after.get("state_error"):
            pre_existing.append("object is in an error state")
    elif after.get("state_error"):
        blocking = "is newly in an error/invalid recompute state"
    if blocking is None:
        if before.get("shape_valid") is False:
            if after.get("shape_valid") is False:
                pre_existing.append("shape is invalid")
        elif before.get("shape_valid") is True \
                and after.get("shape_valid") is False:
            blocking = "shape became invalid (it was valid before the apply)"
    if blocking is None and before.get("solids"):
        solids = after.get("solids")
        volume = after.get("volume")
        if not solids:
            blocking = ("lost all solids (had %s before the apply)"
                        % before.get("solids"))
        elif volume is not None and volume <= 0:
            blocking = ("solid volume is not positive (%s; was %s before "
                        "the apply)" % (volume, before.get("volume")))
    return blocking, "; ".join(pre_existing) or None


def _solve_problem(obj):
    solve = getattr(obj, "solve", None)
    if callable(solve):
        try:
            status = solve()
        except Exception as exc:
            return "solve failed: %s" % exc
        if isinstance(status, int) and status != 0:
            return "solve status %s" % status
    messages = getattr(obj, "SolverMessages", None)
    if messages:
        text = " ".join(str(item) for item in messages) \
            if isinstance(messages, (list, tuple)) else str(messages)
        lowered = text.lower()
        if "conflict" in lowered:
            return "conflicting constraints: %s" % text
        if "redundant" in lowered:
            return "redundant constraints: %s" % text
        if "over-constrained" in lowered or "over constrained" in lowered:
            return "over-constrained sketch: %s" % text
    status = getattr(obj, "solve_status", None)
    if isinstance(status, str) and status:
        lowered = status.lower()
        if "conflict" in lowered or "redundant" in lowered or "error" in lowered:
            return status
    return None


def _face_problem(text):
    return "makeElementFace" in text and "invalid" in text.lower()


def validate_document(doc, records, console_lines=None, baseline=None,
                      console_baseline=None):
    """Check touched sketches and shapes; returns a report-ready record.

    T-216: with a baseline (from snapshot() before the apply) only
    regressions block: a solid that lost its solids/volume, a shape that was
    valid and is now invalid, an object newly in an error state. Problems that
    already existed are non-blocking 'pre-existing' warnings. Sketch solve
    problems and the makeElementFace console rule block as before. Without a
    baseline the absolute check runs, but Volume is skipped for shapes with no
    solids.
    """
    warnings = []
    checked = []
    invalid = []
    if doc is None:
        return {"valid": None, "reason": None, "warnings": warnings,
                "checked": checked, "console": list(console_lines or []),
                "baseline": baseline}
    objects = []
    for record in records or []:
        name = record.get("object")
        if not name or name in objects:
            continue
        objects.append(name)
    names = list(objects)
    for name in baseline or {}:
        if name not in names:
            names.append(name)
    after_state = {}
    for name in names:
        obj = doc.getObject(name)
        if obj is None:
            continue
        checked.append(name)
        if name in objects:
            problem = _solve_problem(obj)
            if problem:
                invalid.append((name, problem))
                warnings.append({"object": name, "message": problem})
                continue
        if baseline is None:
            problem = _shape_problem(obj)
            if problem:
                invalid.append((name, problem))
                warnings.append({"object": name, "message": problem})
            continue
        now = describe_object(obj)
        after_state[name] = now
        before = baseline.get(name)
        if before is None:
            problem = _shape_problem(obj)
            if problem:
                invalid.append((name, problem))
                warnings.append({"object": name, "message": problem})
            continue
        problem, existing = _regression(before, now)
        if problem:
            invalid.append((name, problem))
            warnings.append({"object": name, "message": problem})
        if existing:
            warnings.append({"object": name,
                             "message": "pre-existing: %s" % existing,
                             "problem": existing,
                             "label": now.get("label"),
                             "body": now.get("body"),
                             "body_label": now.get("body_label"),
                             "pre_existing": True})
    console_entries = console_warnings(console_lines, objects)
    # G-097: with a console baseline (console_baseline()) a makeElementFace
    # line the unchanged model already printed is pre-existing, not a block.
    known = {}
    if console_baseline is not None:
        for entry in console_warnings(console_baseline, objects):
            text = entry.get("message") or ""
            if _face_problem(text):
                known[text] = known.get(text, 0) + 1
    for entry in console_entries:
        text = entry.get("message") or ""
        if not _face_problem(text):
            continue
        if known.get(text):
            known[text] -= 1
            entry["message"] = "pre-existing: %s" % text
            entry["pre_existing"] = True
            continue
        invalid.append((entry.get("object") or "model", text))
    warnings.extend(console_entries)
    reason = None
    if invalid:
        name, problem = invalid[0]
        reason = "%s %s" % (name, problem)
    result = {"valid": not invalid, "reason": reason,
              "warnings": warnings, "checked": checked,
              "console": list(console_lines or []),
              "baseline": baseline}
    if console_baseline is not None:
        result["console_baseline"] = list(console_baseline)
    if baseline is not None:
        result["after"] = after_state
    return result


# --------------------------------------------------------------- T-217 notes
NOTE_SUFFIX = ("this comes from the CAD model, not OptiFEM")
FACE_HINT = ("FreeCAD may print makeElementFace warnings in the Report view")


def _problems(record):
    found = []
    if record.get("state_error"):
        found.append("object is in an error state")
    if record.get("shape_valid") is False:
        found.append("shape is invalid")
    return "; ".join(found) or None


def restored_problems(after, baseline=None):
    """Non-blocking warnings for a Restore result (T-217).

    `after` is snapshot() of the reverted document, `baseline` the first
    apply's snapshot (taken before anything was applied). Restore returns the
    model to those original values, so a problem that was there in the
    baseline is pre-existing; a problem with no baseline record is also a
    model note (the values are the operator's own), worded without the
    'pre-existing' claim being verified.
    """
    warnings = []
    for name, record in (after or {}).items():
        problem = _problems(record or {})
        if not problem:
            continue
        before = (baseline or {}).get(name)
        verified = bool(before) and bool(_problems(before))
        warnings.append({"object": name,
                         "message": "pre-existing: %s" % problem,
                         "problem": problem,
                         "label": record.get("label"),
                         "body": record.get("body"),
                         "body_label": record.get("body_label"),
                         "pre_existing": True,
                         "baseline_confirmed": verified})
    return warnings


def model_notes(warnings):
    """Group pre-existing warnings per Body: [{display, objects, problem}].

    A Body and its features collapse into one item named by the Body Label
    plus the feature's internal Name, e.g. 'Hardwood_Connector (Pad001)'.
    """
    groups = []
    index = {}
    for item in warnings or []:
        if not isinstance(item, dict) or not item.get("pre_existing"):
            continue
        name = item.get("object") or "model"
        key = item.get("body") or name
        group = index.get(key)
        if group is None:
            group = {"key": key, "body": item.get("body"),
                     "body_label": item.get("body_label"),
                     "objects": [], "features": [], "labels": {},
                     "problems": []}
            index[key] = group
            groups.append(group)
        if name not in group["objects"]:
            group["objects"].append(name)
            group["labels"][name] = item.get("label")
            if name != item.get("body"):
                group["features"].append(name)
        problem = item.get("problem") or str(
            item.get("message") or "").replace("pre-existing: ", "")
        for part in problem.split("; "):
            if part and part not in group["problems"]:
                group["problems"].append(part)
    notes = []
    for group in groups:
        if group["body"]:
            title = group["body_label"] or group["body"]
            inner = group["features"] or [group["body"]]
        else:
            name = group["objects"][0]
            title = group["labels"].get(name) or name
            inner = [name]
        display = "%s (%s)" % (title, ", ".join(inner))
        problem = " and ".join(
            "is in an error state" if text == "object is in an error state"
            else text for text in group["problems"]) or "has a problem"
        notes.append({"display": display, "objects": list(group["objects"]),
                      "problem": problem})
    return notes


def note_text(notes):
    """'Model note: ...' for the Run tab and the log, or None."""
    if not notes:
        return None
    parts = ["%s %s" % (item["display"], item["problem"]) for item in notes]
    text = "Model note: %s at these values \u2014 %s" % (
        "; ".join(parts), NOTE_SUFFIX)
    if any("shape is invalid" in item["problem"] for item in notes):
        text += "; " + FACE_HINT
    return text + "."
