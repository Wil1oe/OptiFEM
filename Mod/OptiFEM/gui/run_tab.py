"""Run tab v1 (T-151): preflight, detached runs, reconnect, results.

The module is import-safe without Qt and without FreeCAD so the pure helpers can
be unit-tested and the widget can be built offscreen with only PySide.
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from OptiFEM.core import mesh_advisor, mesh_settings

# Mod/OptiFEM/gui/run_tab.py -> parents[1] is the addon, parents[3] the repo
# root of a development tree. The installed addon has no repo root, so nothing
# here may resolve to FreeCAD's snap common directory (T-156).
ADDON = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[3]

# T-238: 'convergence' (F-03) is a separate mode; it is not part of the chain.
MODES = ("pilot", "campaign", "optimize", "export", "report", "convergence")
STRATEGIES = ("detailed", "tie", "clamp")
STRATEGY_TITLES = {
    "detailed": "Detailed (contact)",
    "tie": "Sizing (bonded tie)",
    "clamp": "Sizing (clamp)",
}
SELECTIONS = ("surrogate", "direct")
SELECTION_TIPS = {
    "surrogate": "Surrogate: fit a GP and NSGA, requires holdout R2 >= 0.80. "
                 "Direct: choose the minimum-mass measured feasible DOE row, no "
                 "surrogate - recommended for contact or other non-smooth responses.",
    "direct": "Direct: choose the minimum-mass measured feasible DOE row, no "
              "surrogate, no R2 gate. Recommended for contact or other non-smooth "
              "responses where the GP fit is unreliable.",
}

# T-228 (G-109): the one set of terminal stage states. '--status' returns
# running|done|stalled|failed|stopped (cli/run_study.STATUS_STATES), status_view
# turns an exit record into 'refused', and final_view/_honest_view produce
# completed|failed|stalled|refused|stopped. Any of these with the stage
# process gone means the stage is over and the Run tab must decide.
TERMINAL_STATES = frozenset(("done", "completed", "failed", "refused", "stopped",
                             "stalled"))


def is_terminal(state):
    return str(state or "") in TERMINAL_STATES


def payload_alive(payload):
    """The --status payload names a stage pid that is alive right now."""
    payload = payload or {}
    pid = payload.get("pid")
    return bool(payload.get("alive") and pid and pid_alive(pid))


def stage_finished(state, alive, payload=None):
    """True when a stage is over (T-228): the launched process is gone and
    the status is a terminal state, or nothing else says a stage process is
    alive (no payload, an unknown or stale 'running' state). Only a payload
    whose own stage pid is verifiably alive keeps the stage live."""
    if alive:
        return False
    if is_terminal(state):
        return True
    return not payload_alive(payload)


def apply_selection(study, selection):
    """Copy of the study with optimization.selection set (never mutates input)."""
    if selection not in SELECTIONS:
        raise ValueError("unknown selection %r" % (selection,))
    derived = json.loads(json.dumps(study or {}))
    optimization = dict(derived.get("optimization") or {})
    optimization["selection"] = selection
    derived["optimization"] = optimization
    return derived


def write_selection(study_path, selection):
    """Write optimization.selection into an existing study file in place."""
    from OptiFEM.core import study as study_mod
    # Merge into the file on disk and replace it atomically (T-211).
    return study_mod.update_file(
        study_path, lambda study: apply_selection(study, selection))


def joint_model(study):
    """'contact' when the study asks for a contact joint, else the joint_model."""
    study = study or {}
    explicit = str(study.get("joint_model") or "").strip().lower()
    if explicit in ("contact", "detailed"):
        return "detailed"
    if explicit in ("tie", "clamp"):
        return explicit
    for pair in ((study.get("contacts") or {}).get("pairs") or []):
        if str(pair.get("type", "")).lower() == "contact":
            return "detailed"
    return explicit or "detailed"


STRATEGY_TIPS = {
    "detailed": "Full frictional contact between the joint faces. Use this for "
                "the sign-off model: it carries slip, separation and bolt "
                "preload effects.",
    "tie": "Bonded idealisation: the joint faces are tied and slip is ignored. "
           "Cheap and stable for sizing; verify the final design with Detailed.",
    "clamp": "Rigid idealisation: the joint plane is clamped and the joint faces "
             "are ignored entirely. Fastest; ignores slip, separation and load "
             "transfer through the bolt. Verify the final design with Detailed.",
}

# T-234: compact Run tab wording. Visible labels stay short; the long
# explanations live in these tooltips.
STRATEGY_SHORT = {"detailed": "Detailed contact", "tie": "Tie", "clamp": "Clamp"}
STRATEGY_NOTE = ("Tie and clamp write study-ui-<strategy>.json; the master "
                 "study is untouched.")
CHAIN_TIP = ("Full chain: pilot %s optimize %s export %s report, in order. "
             "Optimize runs its own DOE, so Campaign stays a separate single "
             "mode." % ((chr(0x2192),) * 3))
DOT = " %s " % chr(0x00B7)
_PATH_SEPARATORS = (" from ", "; looked at ", "; see the log at ", " not found in ")


def compact_reason(text):
    """Visible part of a banner whose tail names a path or a listing:
    'Pilot passed (7.0 s) from /x/result.json' -> 'Pilot passed (7.0 s)'.
    The full text belongs in the tooltip."""
    text = str(text or "").strip()
    best = None
    for sep in _PATH_SEPARATORS:
        index = text.find(sep)
        if index > 0 and (best is None or index < best[0]):
            best = (index, sep)
    if best is None:
        return text
    index, sep = best
    short = text[:index]
    if sep == " not found in ":
        short += " not found"
    return short


def _approx_duration(value):
    """'0:25:13' -> '~25 min', '1:12:00' -> '~1.2 h'; other text unchanged."""
    parts = str(value).strip().split(":")
    try:
        numbers = [float(part) for part in parts]
    except ValueError:
        return str(value).strip()
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60.0 + number
    if seconds < 60:
        return "<1 min"
    if seconds < 3600:
        return "~%d min" % round(seconds / 60.0)
    return "~%.1f h" % (seconds / 3600.0)


def compact_eta(text):
    """Short ETA for the info line, '' when unknown (the full line, with
    its reason, goes in the tooltip)."""
    text = str(text or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if "n/a" in lowered or "unavailable" in lowered:
        return ""
    head = text.split(" (", 1)[0].strip()
    if head.startswith("ETA:"):
        return "ETA " + _approx_duration(head[len("ETA:"):])
    if head.startswith("Time remaining:"):
        return head[len("Time remaining:"):].strip()
    return head


def compact_warning(text):
    """One short line per mesh warning: parentheticals (except element
    types like '(C3D10)') and the trailing 'check the estimate' advice go
    to the tooltip."""
    text = str(text or "")
    out = re.sub(r"\s*\((?!C3D)[^()]*(?:\([^()]*\)[^()]*)*\)", "", text)
    out = re.sub(r";\s*check the memory estimate.*$", "", out).strip()
    if out:
        out = out[0].upper() + out[1:]
    return out


def timeout_short(timeout_s, est):
    """(short, full) when the per-sample timeout is shorter than the
    estimated time per run, else ('', '')."""
    full = mesh_advisor.timeout_hint(timeout_s, est)
    if not full:
        return "", ""
    per_run = float((est or {}).get("time_per_run_s") or 0.0)
    return ("Shorter than the ~%s estimated per run; samples will be killed."
            % _minutes(per_run), full)


def advisor_pending(advisor, samples, pareto, selection):
    """True when the sampling advisor suggests something the settings do
    not already have (fewer samples than its range, another Pareto points
    value, or another selection)."""
    if not advisor:
        return False
    try:
        if int(samples) < int(advisor["samples"][0]):
            return True
        if int(pareto) != int(advisor["min_pareto_points"]):
            return True
    except (KeyError, TypeError, ValueError, IndexError):
        return False
    recommend = advisor.get("recommend_selection")
    return bool(recommend and selection != recommend)


def advisor_short(advisor):
    """'Suggested: 24–48 samples · 1 Pareto point · Direct'."""
    if not advisor:
        return ""
    low, high = advisor["samples"]
    points = int(advisor["min_pareto_points"])
    text = "Suggested: %d%s%d samples%s%d Pareto point%s" % (
        low, chr(0x2013), high, DOT, points, "" if points == 1 else "s")
    recommend = advisor.get("recommend_selection")
    if recommend:
        text += DOT + recommend.capitalize()
    return text


def advisor_full(advisor):
    if not advisor:
        return ""
    parts = ["Sampling advisor: " + advisor.get("hint", "")]
    for key in ("selection_reason", "warning"):
        if advisor.get(key):
            parts.append(advisor[key])
    return " ".join(parts)


FAILURES = {
    "S001": ("Meshing failed", "Reduce the mesh size or fix the geometry, then retry."),
    "S002": ("Solver input rejected", "Open the log; the deck is malformed (check contacts and loads)."),
    "S003": ("Solver diverged", "Lower the load or increase the step count; contact models may need a smaller step."),
    "S004": ("Solver aborted on the deck", "The .inp was rejected before solving; inspect the first error line in the log."),
    "S005": ("Solver crashed", "Reduce the mesh or run with fewer workers; report the ccx tail."),
    "S006": ("Rigid-body motion", "Add or widen the fixed BCs and check that contacts actually connect the parts."),
    "S009": ("Worker exception",
             "An uncaught exception stopped the variant; its class and message are in result.json and the run log."),
    "R001": ("Out of memory: stopped to protect the machine",
             "The memory watchdog killed this run when MemAvailable fell below half "
             "the reserve; use a coarser mesh or fewer workers."),
    "C001": ("Contact could not be resolved", "Pick explicit contact faces or set the pair to ignore."),
    "D001": ("Document/parameter error", "Recompute the model and re-check the parameter bindings."),
    "P010": ("Parameter binding invalid", "Open Parameters and fix the binding target."),
    "P011": ("Duplicate parameter ids", "Rename one of the duplicated parameters."),
    "P012": ("Material missing for a part", "Open Parts & Materials and assign a material to every part."),
    # T-225: a stage that never ran is 'refused', never 'complete'.
    "X001": ("Refused: not enough memory",
             "The memory guard refused the launch; use a coarser mesh or fewer workers."),
    "X002": ("Refused: results computed with another mesh",
             "Re-run optimize with the current mesh (or report the old results "
             "with --allow-stale-mesh)."),
    "X003": ("Refused: missing or invalid inputs",
             "Fix the study inputs named in the reason, then start again."),
    "X004": ("Refused: the work directory is locked",
             "Another run owns this work directory; stop it or wait for it to end."),
    "X005": ("Stage produced no result",
             "The stage exited without writing its result; open the log for the "
             "first error line."),
}


def failure_text(code):
    """Plain-English text for a failure code; never returns a bare UNKNOWN."""
    if not code:
        return ("Run failed", "Open the log for the first error line.")
    key = str(code).strip().upper()
    if key in FAILURES:
        return FAILURES[key]
    if key == "UNKNOWN":
        return ("Run failed (unclassified)",
                "The log has no recognised error; open it for the first error line.")
    return ("Unexpected failure (%s)" % key,
            "Unknown code: copy the diagnostics and check the worker log.")


def recorded_versions(workdir):
    """Toolchain versions recorded by the last run (result.json or summary)."""
    summary = _read_json(Path(workdir) / "summary.json") if workdir else None
    versions = dict((summary or {}).get("versions") or {})
    for item in run_results(workdir):
        if item.get("versions"):
            versions.update(item["versions"])
            break
    older = sorted(Path(workdir).glob("pilot-*/summary.json")) if workdir else []
    for path in reversed(older):
        newer = _read_json(path) or {}
        versions = dict(newer.get("versions") or versions)
        break
    return versions


def resolve_study_path(study_path=None):
    """The active study a panel/widget should write (T-167).

    Order: an explicit path, the active FreeCAD document's OptiFEM_StudyPath,
    the document folder's study.json, then the dock lookup.
    """
    candidates = []
    if study_path:
        candidates.append(Path(study_path))
    try:
        import FreeCAD
        document = FreeCAD.ActiveDocument
    except Exception:
        document = None
    if document is not None:
        stored = getattr(document, "OptiFEM_StudyPath", None)
        if stored:
            candidates.append(Path(stored))
        base = getattr(document, "FileName", "") or ""
        if base:
            candidates.append(Path(base).parent / "study.json")
    try:
        from OptiFEM.ui import docks
        dock_path, _workdir = docks._study_paths()
        if dock_path:
            candidates.append(Path(dock_path))
    except Exception:
        pass
    for candidate in candidates:
        if candidate and candidate.is_file():
            return candidate
    return None


def settings_path(study_path):
    """Per-study Run-tab settings file (T-164)."""
    return Path(study_path).parent / "study-ui-settings.json"


def save_ui_settings(study_path, settings):
    if not study_path:
        return None
    path = settings_path(study_path)
    payload = {key: settings.get(key) for key in
               ("samples", "workers", "seed", "mode", "strategy", "selection",
                "full_chain", "workdir", "min_pareto_points", "timeout_min",
                "threads_per_worker", "advanced_open", "offload_open")}
    try:
        path.write_text(json.dumps(payload, indent=2) + chr(10), encoding="utf-8")
    except OSError:
        return None
    return path


def load_ui_settings(study_path):
    if not study_path:
        return {}
    path = settings_path(study_path)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _real(path):
    try:
        return Path(os.path.realpath(str(Path(str(path)).expanduser())))
    except (OSError, ValueError, TypeError):
        return Path(str(path))


def _document_workdir(study_path, document=None):
    """OptiFEM_Workdir of the document that belongs to this study, if any.

    An explicit document is trusted; otherwise only the active FreeCAD
    document whose OptiFEM_StudyPath or folder matches the study counts, so a
    workdir is never borrowed from another study's document."""
    if document is None:
        try:
            import FreeCAD  # type: ignore
            candidate = FreeCAD.ActiveDocument
        except Exception:
            candidate = None
        if candidate is None or not study_path:
            return None
        stored = getattr(candidate, "OptiFEM_StudyPath", None) or ""
        base = getattr(candidate, "FileName", "") or ""
        target = _real(study_path)
        same = bool(stored) and _real(stored) == target
        if not same and base:
            same = _real(Path(base).parent / "study.json") == target
        if not same:
            return None
        document = candidate
    value = getattr(document, "OptiFEM_Workdir", None)
    return str(value) if value else None


def _as_workdir(value, folder):
    path = Path(str(value).strip()).expanduser()
    return path if path.is_absolute() else folder / path


def resolve_workdir(study_path, document=None, hint=None):
    """The Run tab's working folder for a study: one source of truth (T-236).

    Precedence:
      1. study-ui-settings.json 'workdir' beside the study, when set
         (a relative value is relative to the study folder);
      2. the study document's OptiFEM_Workdir property, else ``hint`` (the
         workdir an entry point was handed for this same study);
      3. <study folder>/run.

    study.json ui.working_dir is the folder study.json is saved into
    (core/study_save), so its /run is rule 3; it is not read on its own
    because a copied study keeps a stale absolute ui.working_dir.
    Returns a Path, or None without a study.
    """
    if not study_path:
        return None
    folder = Path(str(study_path)).parent
    persisted = load_ui_settings(study_path).get("workdir")
    if persisted and str(persisted).strip():
        return _as_workdir(persisted, folder)
    stored = _document_workdir(study_path, document) or hint
    if stored and str(stored).strip():
        return _as_workdir(stored, folder)
    return folder / "run"


def workdir_source(study_path, document=None, hint=None):
    """Which rule of resolve_workdir() picked the folder (tooltip text)."""
    if not study_path:
        return "no study"
    if str(load_ui_settings(study_path).get("workdir") or "").strip():
        return "study-ui-settings.json"
    if _document_workdir(study_path, document) or hint:
        return "document"
    return "default: study folder/run"


def inside_workdir(path, workdir):
    """True when ``path`` is the workdir itself or below it (real paths).
    Containment for Resume, Stop and progress (T-236, G-117)."""
    if not path or not workdir:
        return False
    target, root = _real(path), _real(workdir)
    return target == root or root in target.parents


def short_path(path, parts=2):
    """'…/parent/name' for one-line messages; full paths go in tooltips."""
    if not path:
        return ""
    pieces = Path(str(path)).parts
    if len(pieces) <= parts + 1:
        return str(path)
    return chr(0x2026) + "/" + "/".join(pieces[-parts:])


def folder_name(path):
    """The working folder's own name for short Status lines."""
    return Path(str(path)).name if path else ""


def min_success_fraction(study):
    """Allow the chain to continue when ok/total reaches this fraction (0.90)."""
    value = ((study or {}).get("optimization") or {}).get("min_success_fraction")
    try:
        fraction = float(value)
    except (TypeError, ValueError):
        return 0.90
    return min(1.0, max(0.0, fraction))


def chain_verdict(view, threshold=0.90):
    """(continue, message) after a campaign/optimize stage.

    A small failure fraction is tolerated with a warning; below the threshold
    the chain stops. The failed codes are listed in the message.
    """
    view = view or {}
    if view.get("state") in ("refused", "failed", "stopped") and view.get("reason"):
        # T-225: a refused or result-less stage stops the chain with its reason.
        return False, "%s: %s" % (view["state"], view["reason"])
    done = int(view.get("done") or 0)
    failed = int(view.get("failed") or 0)
    total = int(view.get("total") or 0) or (done + failed)
    code = view.get("failure_code") or ""
    if not total:
        return False, "no rows were written"
    ok = max(0, done - 0) if view.get("state") == "completed" else max(0, total - failed)
    ratio = float(ok) / float(total)
    suffix = (" (%s)" % code) if code else ""
    if ratio + 1e-9 >= float(threshold):
        if failed:
            return True, ("ok with %d failed%s (%.0f%% of %d rows)"
                          % (failed, suffix, 100.0 * ratio, total))
        return True, "ok"
    return False, ("failed: %d of %d rows failed%s (%.0f%% ok, need %.0f%%)"
                   % (failed, total, suffix, 100.0 * ratio, 100.0 * float(threshold)))


def elapsed_text(view, started=None, now=None):
    wall = (view or {}).get("wall_s")
    if wall is None and started:
        wall = (now or time.time()) - float(started)
    if wall is None:
        return ""
    return "%.1f s" % float(wall)


def format_duration(seconds):
    """H:MM:SS rounded to the nearest second (T-162)."""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return "0:00:00"
    if total < 0:
        total = 0
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return "%d:%02d:%02d" % (hours, minutes, secs)


def optimize_progress(payload, workdir=None):
    """DOE/infill/verify counts for an optimize run (T-162)."""
    payload = payload or {}
    counts = db_counts(workdir) if workdir else {}
    done = int(payload.get("done") or counts.get("done") or 0)
    failed = int(payload.get("failed") or counts.get("failed") or 0)
    running = int(payload.get("running") or counts.get("running") or 0)
    total = int(payload.get("total") or 0) or sum(counts.values())
    phase = str(payload.get("phase") or "").lower()
    if not phase or phase == "preflight":
        phase = "doe"
        if workdir:
            if (Path(workdir) / "infill").is_dir():
                phase = "infill"
            if (Path(workdir) / "verify").is_dir():
                phase = "verify"
    label = {"doe": "DOE", "infill": "infill", "verify": "verify"}.get(phase, phase)
    text = ("optimize: %s %d/%d" % (label, done, total)
            if total else "optimize: %s starting" % label)
    if running:
        text += " (running %d)" % running
    if failed:
        text += ", %d failed" % failed
    return {"phase": phase, "done": done, "total": total, "running": running,
            "failed": failed, "text": text}


def failure_rows(workdir):
    """Every failed row with its code and message (T-162)."""
    rows = []
    workdir = Path(workdir) if workdir else None
    if not workdir:
        return rows
    for item in run_results(workdir):
        if str(item.get("status")) == "ok":
            continue
        code = item.get("failure_code") or "S009"
        error = item.get("error") or {}
        message = error.get("message") or error.get("type") or ""
        title, hint = failure_text(code)
        rows.append({"code": code, "message": message or title,
                     "hint": hint, "path": item.get("path")})
    return rows


def reason_text(stage, state, reason):
    """The reason without a repeated '<stage> <state>:' prefix."""
    text = str(reason or "see the log").strip()
    head = "%s %s:" % (stage, state)
    if stage and text.lower().startswith(head.lower()):
        text = text[len(head):].strip() or text
    return text


def status_line(stage, view, elapsed=None, chain=False, log=None, folder=None):
    """One compact status line: stage, result, counts, time (T-159).
    ``folder`` (the working folder's name, T-236) is named in refusals and
    failures: 'report refused in run-test: ...'."""
    view = view or {}
    where = (" in %s" % folder) if folder else ""
    state = view.get("state")
    done = int(view.get("done") or 0)
    total = int(view.get("total") or 0)
    failed = int(view.get("failed") or 0)
    code = view.get("failure_code") or ""
    time_text = ""
    if elapsed is not None:
        time_text = ", %s" % format_duration(elapsed)
    prefix = ("full chain: %s" % stage) if chain and stage else (stage or "run")
    if state == "refused":
        return "%s refused%s: %s" % (prefix, where, reason_text(
            stage, "refused", view.get("reason")))
    if state == "failed" and view.get("reason"):
        return "%s failed%s: %s%s" % (prefix, where, reason_text(
            stage, "failed", view["reason"]), time_text)
    if state == "failed":
        counts = "%d/%d" % (max(0, total - failed), total or (done + failed))
        if failed:
            counts += ", %d failed%s" % (failed, (" " + code) if code else "")
        return "%s failed (%s)%s" % (prefix, counts, time_text)
    orders = order_label(view.get("mesh_orders"))
    if orders:
        time_text = ", %s%s" % (orders, time_text)
    if state in ("completed",):
        counts = "%d/%d" % (done or total, total or done)
        if failed:
            counts += ", %d failed%s" % (failed, (" " + code) if code else "")
        return "%s complete (%s)%s" % (prefix, counts, time_text)
    if state == "stopped":
        return ("Stopped by user: %s, %d done / %d total; no further stages will run"
                % (stage or "run", done, total))
    if state in ("stalled",):
        line = "%s: no result written (%d/%d)%s" % (prefix, done, total, time_text)
        if log:
            line += " (log: %s)" % log
        return line
    head = "%s: %d/%d done" % (prefix, done, total)
    if failed:
        head += ", %d failed" % failed
    return head + time_text


def diagnose_run(workdir):
    """Best-effort read of the last run log for the failed variant (T-159)."""
    workdir = Path(workdir) if workdir else None
    if not workdir or not workdir.is_dir():
        return {"found": False, "reason": "no work directory"}
    logs = [p for p in (workdir / "run.log",) if p.is_file()]
    logs += sorted(workdir.glob("history/*/run.log"),
                   key=lambda p: p.stat().st_mtime, reverse=True)[:1]
    if not logs:
        return {"found": False, "reason": "no run.log"}
    log = logs[0]
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"found": False, "reason": str(exc)}
    tokens = ("largest residual force", "no convergence", "did not converge",
              "traceback", "exception", "error:", "failed", "s009",
              "contact loss", "exit 201")
    needle = None
    for line in reversed(text.splitlines()):
        lowered = line.lower()
        if any(token in lowered for token in tokens):
            needle = line.strip()
            break
    if not needle:
        return {"found": False, "log": str(log), "reason": "no error line in the log"}
    lowered = needle.lower()
    code = None
    kind = "solver"
    if ("largest residual force" in lowered or "no convergence" in lowered
            or "did not converge" in lowered):
        code, kind = "S001", "solver/non-convergence"
    elif any(token in lowered for token in ("contact", "tie constraint", "surface")):
        code, kind = "C001", "model/contact"
    elif any(token in lowered for token in ("geometry", "jacobian", "gmsh", "mesh")):
        code, kind = "M002", "model/geometry"
    elif any(token in lowered for token in ("traceback", "exception", "typeerror",
                                            "keyerror", "attributeerror")):
        code, kind = "S009", "worker-exception"
    elif "exit 201" in lowered:
        code = "S004"
    return {"found": True, "log": str(log), "line": needle, "kind": kind,
            "code": code, "model_side": kind.startswith("model")}


def _limits(study):
    limits = ((study or {}).get("optimization") or {}).get("limits") or {}
    return limits.get("max_displacement_mm"), limits.get("max_stress_mpa")


def _active_params(study):
    out = []
    for parameter in (study or {}).get("parameters") or []:
        if parameter.get("fixed") or parameter.get("type") == "derived":
            continue
        if parameter.get("active", True) is False:
            continue
        out.append(parameter)
    return out


def _min_wall_mm(study):
    # T-222: the rule lives in core.mesh_settings; the preflight has always
    # looked at every parameter, active or not.
    return mesh_settings.min_wall_mm(study, active_only=False)


def mesh_stale(study, workdir, study_path=None):
    """T-222 banner, T-233 result signature: stale when the results' mesh
    (T-222 wording) or the study inputs they were computed with (contact
    model, model file, materials, loads, ...) differ from the study now."""
    if not workdir:
        return {"stale": False, "message": ""}
    try:
        from OptiFEM.core import result_signature
        return result_signature.staleness(study or {}, workdir,
                                          study_path=study_path,
                                          use_override=False)
    except Exception:  # pragma: no cover - a broken artifact never blocks the tab
        return {"stale": False, "message": ""}


def preflight(study, study_path=None, workdir=None, disk_free=None,
              per_run_bytes=None, versions=None, has_document=True):
    """Return preflight rows: {key, level, text, fix, tab}.

    level: 'ok' | 'warn' | 'error'. Errors block Start; warnings do not.
    """
    rows = []

    def add(key, level, text, fix="", tab=""):
        rows.append({"key": key, "level": level, "text": text, "fix": fix, "tab": tab})

    study = study or {}
    if study_path and not Path(study_path).is_file():
        add("study", "error", "study.json not found", "Save the study first.", "study")
    elif not study:
        add("study", "error", "No study loaded", "Create or open a study.", "study")
    else:
        add("study", "ok", "Study loaded", "", "study")

    if not has_document:
        add("model", "error", "No document open", "Open the model document.", "study")
    else:
        add("model", "ok", "Document open", "", "study")

    params = _active_params(study)
    if params:
        add("parameters", "ok", "%d sampled parameter(s)" % len(params), "", "parameters")
    else:
        add("parameters", "error", "No sampled parameters",
            "Add at least one continuous parameter.", "parameters")

    parts = study.get("parts") or []
    missing = [str(part.get("name")) for part in parts if not part.get("material")]
    materials_file = study.get("materials_file")
    if not parts and not study.get("material"):
        add("materials", "error", "No materials declared",
            "Assign a material to every part (P012).", "parts")
    elif missing:
        add("materials", "error", "Parts without material: %s" % ", ".join(missing),
            "Assign a material to each part (P012).", "parts")
    elif materials_file and not (Path(study_path).parent / materials_file).is_file():
        add("materials", "error", "materials file %r not found" % materials_file,
            "Fix the materials_file path (P012).", "parts")
    else:
        add("materials", "ok", "Materials resolve for every part", "", "parts")

    fixed = [load for load in (study.get("loads") or [])
             if str(load.get("type", "")).lower() == "fixed"]
    if fixed:
        add("fixed", "ok", "%d fixed BC(s)" % len(fixed), "", "loads")
    else:
        add("fixed", "error", "No fixed boundary condition",
            "Add a fixed BC so the model is not free to move.", "loads")

    edge_targets = []
    for load in study.get("loads") or []:
        target = load.get("target") or {}
        if str(target.get("sub", "")).startswith("Edge"):
            edge_targets.append(load.get("id") or load.get("name") or "load")
    if edge_targets:
        add("targets", "error", "Edge targets not supported: %s" % ", ".join(edge_targets),
            "Pick a face or a box target instead.", "loads")
    else:
        add("targets", "ok", "Targets resolve to faces/boxes", "", "loads")

    contacts = study.get("contacts") or {}
    pairs = list(contacts.get("pairs") or [])
    if not pairs and len(parts) > 1:
        add("contacts", "warn", "Multiple parts but no contact pairs",
            "Review the Contacts tab; parts will not transfer load.", "contacts")
    elif any(str(pair.get("type", "")).lower() == "contact"
             and not (pair.get("face_a") or pair.get("face_b")) for pair in pairs):
        add("contacts", "warn", "Contact pair without explicit faces",
            "Pick faces or set the pair to ignore.", "contacts")
    else:
        add("contacts", "ok", "%d contact pair(s) resolved or ignored" % len(pairs), "", "contacts")

    disp_limit, stress_limit = _limits(study)
    if disp_limit is None or stress_limit is None:
        add("limits", "error", "limits missing",
            "Set max displacement and max stress in Constraints && Limits.",
            "constraints")
    else:
        add("limits", "ok", "Limits %.3g mm / %.3g MPa" % (disp_limit, stress_limit), "", "loads")

    # T-222: a study without a mesh key runs at the default (8 mm, order 1).
    mesh_size = float(mesh_settings.effective_mesh(study, use_override=False)["size"])
    wall = _min_wall_mm(study)
    if wall and mesh_size and mesh_size >= wall / 2.0:
        add("mesh-wall", "warn", "Mesh size %.3g mm is coarse for a %.3g mm wall"
            % (mesh_size, wall), "Use a mesh size below %.3g mm." % (wall / 2.0), "parts")
    elif wall:
        add("mesh-wall", "ok", "Mesh size %.3g mm vs wall %.3g mm" % (mesh_size, wall), "", "parts")
    else:
        add("mesh-wall", "ok", "Wall thickness not inferred from parameters", "", "parts")

    estimate = per_run_bytes or 0
    if disk_free is not None and estimate:
        if disk_free < estimate * 3:
            add("disk", "warn", "Low disk: %.2f GiB free, ~%.2f MiB per run"
                % (disk_free / 2**30, estimate / 2**20),
                "Free space or reduce the variant count.", "")
        else:
            add("disk", "ok", "Disk %.2f GiB free (%.2f MiB/run)"
                % (disk_free / 2**30, estimate / 2**20), "", "")
    else:
        add("disk", "ok", "Disk estimate unavailable until the pilot runs", "", "")

    versions = versions or {}
    missing_tools = [name for name in ("gmsh", "ccx") if not versions.get(name)]
    if missing_tools:
        add("version", "warn", "Tool version unknown: %s" % ", ".join(missing_tools),
            "Check that gmsh and ccx are on PATH.", "")
    else:
        add("version", "ok", "gmsh %s / ccx %s" % (versions.get("gmsh"), versions.get("ccx")),
            "", "")

    return rows


def preflight_blocks(rows):
    return any(row.get("level") == "error" for row in rows)


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def order_view(run_dir=None, payload=None, results=None):
    """Requested vs actual element order of this run (T-230).

    The --status payload's mesh_orders wins (run_study computes it from the
    run's results); otherwise the given results, or the run_dir's results.
    Returns core.mesh_advisor.order_outcome() or None."""
    orders = (payload or {}).get("mesh_orders")
    if isinstance(orders, dict) and orders.get("total"):
        return orders
    if results is None:
        results = run_results(run_dir) if run_dir else []
    return mesh_advisor.order_outcome(results)


def order_label(orders):
    """Short progress-line text: 'order 2' or 'order 1 (2 requested)'."""
    if not orders:
        return ""
    actual = list(orders.get("actual") or [])
    text = "order %s" % "/".join(str(value) for value in actual)
    if orders.get("warning"):
        text += " (%s requested)" % orders.get("requested")
    return text


def run_results(workdir):
    """Every variant result.json under the workdir, with its wall time."""
    workdir = Path(workdir) if workdir else None
    if not workdir or not workdir.is_dir():
        return []
    paths = []
    for pattern in ("variants/*/run/result.json", "pilot/variants/*/run/result.json",
                    "pilot-*/variants/*/run/result.json",
                    "verify/*/run/result.json"):
        paths.extend(sorted(workdir.glob(pattern)))
    results = []
    for path in paths:
        payload = _read_json(path)
        if isinstance(payload, dict):
            results.append(dict(payload, path=str(path)))
    return results


def run_token(workdir=None):
    """Unique, sortable token for one launch (T-161: never reuse a token)."""
    base = time.strftime("%Y%m%d-%H%M%S")
    for _attempt in range(64):
        token = "%s-%s" % (base, uuid.uuid4().hex[:4])
        if workdir is None or not (Path(workdir) / ("pilot-%s" % token)).exists():
            return token
    return "%s-%s" % (base, uuid.uuid4().hex[:8])


def archive_run_state(workdir, token=None):
    """Move a previous run's summary/status into history/ before a new launch.

    Returns the moved paths. Without this a finished pilot in the workdir made
    the next Start look instantly complete (T-158).
    """
    workdir = Path(workdir) if workdir else None
    if not workdir or not workdir.is_dir():
        return []
    history = workdir / "history"
    archive, moved = (history / (token or run_token())), []
    targets = [("summary.json", "summary.json"), ("status.json", "status.json"),
               ("variants", "variants"), ("pilot/variants", "pilot-variants"),
               ("study.db", "study.db"), ("study.db-wal", "study.db-wal"),
               ("study.db-shm", "study.db-shm")]
    for relative, name in targets:
        source = workdir / relative
        if not source.exists():
            continue
        archive.mkdir(parents=True, exist_ok=True)
        target = archive / name
        try:
            shutil.move(str(source), str(target))
            moved.append(target)
        except OSError:
            pass
    return moved


def db_counts(workdir):
    """Row counts per status from study.db (empty dict when there is no DB)."""
    path = Path(workdir) / "study.db" if workdir else None
    if not path or not path.is_file():
        return {}
    try:
        from OptiFEM.core import study_db
        con = study_db.connect_readonly(path)
    except sqlite3.Error:
        return {}
    try:
        rows = con.execute("SELECT status, COUNT(*) FROM runs GROUP BY status").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    return {str(status): int(count) for status, count in rows}


DOE_NOT_STARTED = "DOE: not started"


def finished_phases_text(stage, payload):
    """Final counts of a finished sampling stage (T-229), e.g.
    'Optimize: DOE 24/24, verify 1/1' or 'Pilot: 1/1, 1 failed'; None
    without a progress block."""
    progress = (payload or {}).get("progress") or {}
    if not progress:
        return None
    title = STAGE_TITLES.get(stage, str(stage or "run").capitalize())
    phases = [row for row in progress.get("phases") or []
              if row.get("state") and row.get("state") != "planned"]
    if phases:
        bits = []
        for row in phases:
            done = int(row.get("done") or 0)
            failed = int(row.get("failed") or 0)
            label = PHASE_TITLES.get(row.get("phase"), row.get("phase") or "")
            part = "%s %d/%d" % (label, done + failed, int(row.get("total") or 0))
            if failed:
                part += " (%d failed)" % failed
            bits.append(part)
        return "%s: %s" % (title, ", ".join(bits))
    total = int(progress.get("total") or 0)
    if not total:
        return None
    done = int(progress.get("done") or 0)
    failed = int(progress.get("failed") or 0)
    text = "%s: %d/%d" % (title, done + failed, total)
    if failed:
        text += ", %d failed" % failed
    return text


def doe_progress(payload, workdir=None):
    """done/total/running/workers for the DOE box; never 0/0 once rows exist."""
    payload = payload or {}
    counts = db_counts(workdir)
    done = int(payload.get("done") or counts.get("done") or 0)
    failed = int(payload.get("failed") or counts.get("failed") or 0)
    running = int(payload.get("running") or counts.get("running") or 0)
    total = int(payload.get("total") or 0)
    if not total:
        total = sum(counts.values()) or (done + failed + running)
    manifest = {}
    if workdir:
        manifest = _read_json(Path(workdir) / "campaign" / "manifest.json") or {}
    workers = int(payload.get("workers") or manifest.get("workers") or 0)
    text = ("DOE: %d/%d (running %d, workers %d)" % (done, total, running, workers)
            if total else DOE_NOT_STARTED)
    return {"done": done, "total": total, "failed": failed, "running": running,
            "workers": workers, "text": text}


STAGE_TITLES = {"pilot": "Pilot", "campaign": "Campaign", "optimize": "Optimize",
                "export": "Export", "report": "Report", "convergence": "Convergence"}
PHASE_TITLES = {"doe": "DOE", "infill": "infill", "verify": "verify",
                "convergence": "level",
                "campaign": "samples"}


def _minutes(seconds):
    seconds = float(seconds)
    if seconds < 90:
        return "%d s" % max(1, round(seconds))
    if seconds < 5400:
        return "%d min" % round(seconds / 60.0)
    return "%.1f h" % (seconds / 3600.0)


def eta_left_text(progress):
    """'~24 min left', '~20–30 min left', or '' (T-226)."""
    progress = progress or {}
    eta = progress.get("eta_s")
    if eta is None:
        return ""
    low, high = progress.get("eta_low_s"), progress.get("eta_high_s")
    if low is not None and high is not None and _minutes(low) != _minutes(high):
        lo, hi = _minutes(low), _minutes(high)
        if lo.split()[-1] == hi.split()[-1]:
            text = "~%s–%s left" % (lo.split()[0], hi)
        else:
            text = "~%s–%s left" % (lo, hi)
    else:
        text = "~%s left" % _minutes(eta)
    if progress.get("eta_basis") == "estimate":
        text += " (estimate)"
    return text


def eta_detail(progress):
    """The ETA line under the bar: value and basis, or why it is hidden."""
    progress = progress or {}
    left = eta_left_text(progress)
    if not left:
        return "Time remaining: n/a (%s)" % (progress.get("eta_reason")
                                             or "no estimate yet")
    if progress.get("eta_basis") == "measured":
        basis = ("median %s/sample of the last %d finished, %d worker(s)"
                 % (_minutes(progress.get("median_s") or 0),
                    int(progress.get("eta_samples") or 0),
                    int(progress.get("workers") or 1)))
    else:
        basis = "%s, %s/sample" % (progress.get("eta_source") or "mesh estimate",
                                   _minutes(progress.get("median_s") or 0))
    return "Time remaining: %s (%s)" % (left, basis)


def progress_display(stage, payload, chain_index=None, chain_len=None,
                     elapsed=None):
    """Progress bar + label of the running stage (T-226).

    Returns {busy, value (0..100), label, eta}. busy means an indeterminate
    bar (export, report, or before any sample count exists): 0/0 is never
    shown while a stage runs.
    """
    payload = payload or {}
    stage = stage or payload.get("stage") or "run"
    title = STAGE_TITLES.get(stage, str(stage).capitalize())
    prefix = ""
    if chain_index is not None and chain_len:
        prefix = "Stage %d/%d %s · " % (int(chain_index) + 1, int(chain_len), stage)
    progress = payload.get("progress") or {}
    timer = (" · %s" % format_duration(elapsed)) if elapsed is not None else ""
    if stage in ("export", "report"):
        return {"busy": True, "value": 0, "eta": "",
                "label": "%s%s · working…%s" % (prefix, title, timer)}
    total = int(progress.get("total") or payload.get("total") or 0)
    if not progress or not total:
        return {"busy": True, "value": 0, "eta": "",
                "label": "%s%s · starting… (meshing first sample)%s"
                         % (prefix, title, timer)}
    done = int(progress.get("done") or 0)
    failed = int(progress.get("failed") or 0)
    skipped = int(progress.get("skipped") or 0)
    running = int(progress.get("running") or 0)
    workers = int(progress.get("workers") or 1)
    phase = PHASE_TITLES.get(progress.get("phase"), progress.get("phase") or "")
    if stage in ("pilot", "campaign") or progress.get("phase") == "campaign":
        head = "%s%s %d/%d" % (prefix, title, done + failed + skipped, total)
    else:
        head = "%s%s · %s %d/%d" % (prefix, title, phase, done + failed + skipped,
                                     total)
    bits = []
    if failed:
        bits.append("%d failed" % failed)
    if running:
        bits.append("%d running" % running)
    if progress.get("reused"):
        bits.append("%d reused" % int(progress["reused"]))
    if progress.get("incomplete"):
        # T-235: 'done' rows whose result was incomplete are re-run.
        bits.append("%d incomplete (re-run)" % int(progress["incomplete"]))
    if progress.get("kept_aside"):
        # T-235: a fresh Start re-solves; earlier results are kept aside.
        bits.append("%d earlier kept aside" % int(progress["kept_aside"]))
    if progress.get("ignored"):
        # T-233: earlier results of another mesh/inputs are kept, not reused.
        bits.append("%d ignored (other mesh/inputs)" % int(progress["ignored"]))
    threads = progress.get("threads_per_worker")
    if threads:
        # T-227: ccx threads per run (verify: the one-at-a-time rule).
        bits.append("workers %d \u00d7 %d thread%s" % (workers, int(threads),
                                                       "" if int(threads) == 1 else "s"))
    else:
        bits.append("workers %d" % workers)
    label = "%s (%s)" % (head, ", ".join(bits))
    if done + failed + skipped == 0 and running:
        label += " · starting… (meshing first sample)"
    orders = order_label(payload.get("mesh_orders"))
    if orders:
        label += " · " + orders
    left = eta_left_text(progress)
    if left:
        label += " · " + left
    fraction = progress.get("overall")
    if fraction is None:
        fraction = (done + failed + skipped) / float(total)
    return {"busy": False, "value": max(0, min(100, int(100 * float(fraction)))),
            "label": label, "eta": eta_detail(progress),
            "reuse": progress.get("reuse_text") or ""}


def stage_counts(payload):
    """{done, failed, total} of the stage from a --status payload with a
    progress file: an optimize sums its phases (DOE + infill + verify), so
    the final line is never a mix of stores (T-226). None without one."""
    progress = (payload or {}).get("progress") or {}
    if not progress:
        return None
    phases = [row for row in progress.get("phases") or [] if row.get("state")
              and row.get("state") != "planned"]
    if phases:
        return {"done": sum(int(row.get("done") or 0) for row in phases),
                "failed": sum(int(row.get("failed") or 0) for row in phases),
                "total": sum(int(row.get("total") or 0) for row in phases)}
    return {"done": int(progress.get("done") or 0),
            "failed": int(progress.get("failed") or 0),
            "total": int(progress.get("total") or 0)}


def progress_counts(run_dir):
    """done/total of the newest progress file of run_dir (or its stores)."""
    run_dir = Path(run_dir) if run_dir else None
    if not run_dir:
        return None
    best = None
    for pattern in ("campaign/progress.json", "*/campaign/progress.json",
                    "*/*/campaign/progress.json"):
        for path in run_dir.glob(pattern):
            payload = _read_json(path)
            if not isinstance(payload, dict) or not payload.get("total"):
                continue
            if best is None or float(payload.get("started_epoch") or 0) > float(
                    best.get("started_epoch") or 0):
                best = payload
    if best is None:
        return None
    return {"done": int(best.get("done") or 0), "total": int(best.get("total") or 0),
            "failed": int(best.get("failed") or 0), "phase": best.get("phase")}


def run_meta(workdir, run_dir=None):
    """run.json for the current run: the given run_dir, the workdir, or the
    newest pilot-*/run.json. Returns (meta, path)."""
    candidates = []
    if run_dir:
        candidates.append(Path(run_dir) / "run.json")
    if workdir:
        candidates.append(Path(workdir) / "run.json")
        pilots = sorted(Path(workdir).glob("pilot-*/run.json"),
                        key=lambda item: item.stat().st_mtime, reverse=True)
        candidates.extend(pilots[:1])
    for path in candidates:
        meta = _read_json(path)
        if isinstance(meta, dict):
            return meta, path
    return {}, None


def _bounded_results(root, depth=4):
    """result.json files at or below depth, for layouts the globs miss."""
    root = Path(root)
    found = []
    if not root.is_dir():
        return found
    for path in root.rglob("result.json"):
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        if len(relative.parts) <= depth:
            found.append(path)
    return found


def pilot_search(workdir, run_dir=None, token=None, depth=4, strict=True):
    """Ordered pilot candidates plus every path that was searched (T-160).

    The pilot writes run/pilot-<token>/variants/<hash>/run/result.json, so a
    fixed run/variants glob is not enough; run.json supplies run_dir/token.
    """
    meta, meta_path = run_meta(workdir, run_dir)
    token = token or meta.get("run_token")
    base = run_dir or meta.get("run_dir") or workdir
    roots = []
    for candidate in (Path(base) if base else None,
                      Path(workdir) if workdir else None):
        if candidate is not None and candidate.is_dir() and candidate not in roots:
            roots.append(candidate)
    searched, paths = [], []
    for root in roots:
        for pattern in ("variants/*/run/result.json",
                        "pilot*/variants/*/run/result.json",
                        "campaign/variants/*/run/result.json"):
            searched.append(str(root / pattern))
            paths.extend(sorted(root.glob(pattern)))
        searched.append(str(root / ("**/result.json (depth<=%d)" % depth)))
        paths.extend(_bounded_results(root, depth))
    ordered, seen = [], set()
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        preferred = bool(token) and ("pilot-%s" % token) in key
        if strict and token and not preferred:
            # T-161: a previous token's result must not satisfy this run.
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        ordered.append((0 if preferred else 1, -mtime, path))
    ordered.sort(key=lambda item: (item[0], item[1]))
    return {"paths": [item[2] for item in ordered], "searched": searched,
            "run_dir": str(base) if base else None, "token": token,
            "meta": meta, "meta_path": str(meta_path) if meta_path else None}


def pilot_paths(workdir, run_dir=None, token=None):
    """Every candidate pilot result for the current run, newest first."""
    return pilot_search(workdir, run_dir, token)["paths"]


def _summary_wall(result_path):
    """wall_time from the summary beside a variant result (T-161)."""
    path = Path(result_path)
    for parent in path.parents:
        summary = _read_json(parent / "summary.json")
        if isinstance(summary, dict):
            try:
                return float(summary.get("wall_time") or summary.get("wall_s") or 0.0)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def pilot_result(workdir, run_dir=None, token=None, since=None):
    """The newest passing pilot result for this run: {found, path, wall_s, ...}."""
    search = pilot_search(workdir, run_dir, token)
    paths = search["paths"]
    for path in paths:
        if since is not None:
            try:
                if path.stat().st_mtime < float(since):
                    continue
            except OSError:
                continue
        payload = _read_json(path)
        if isinstance(payload, dict) and payload.get("status") == "ok":
            wall = float(payload.get("wall_s") or 0.0)
            if wall <= 0:
                wall = _summary_wall(path)
            return {"found": True, "path": str(path), "wall_s": wall,
                    "candidates": [str(item) for item in paths]}
    return {"found": False, "path": None, "wall_s": None,
            "candidates": [str(item) for item in paths],
            "searched": search["searched"], "run_dir": search["run_dir"],
            "token": search["token"]}


def pilot_wall(workdir, since=None, run_dir=None, token=None):
    """Wall time of a passing pilot result from this run (or None)."""
    return pilot_result(workdir, run_dir, token, since).get("wall_s")


def eta_line(workdir, samples, workers, since=None, overhead=1.10,
             run_dir=None, token=None):
    """'ETA: N min (pilot X s, N samples, W workers, x1.10)' or the empty state."""
    result = pilot_result(workdir, run_dir, token, since)
    if not result["found"]:
        return "ETA: n/a (needs a passing pilot)"
    wall = result.get("wall_s") or 0.0
    if wall <= 0:
        return "ETA unavailable: pilot wall time missing"
    eta = eta_campaign(wall, samples, workers, overhead)
    if not eta:
        return "ETA: n/a (needs samples and workers)"
    return ("ETA: %s (pilot %s, %d samples, %d workers, x%.2f)"
            % (format_duration(eta), format_duration(wall), int(samples),
               int(workers), overhead))


def run_cli(study_path, workdir, args, runner=None, timeout=1800):
    """Run one CLI action synchronously; (ok, stdout, stderr, command)."""
    runner = Path(runner) if runner else resolve_runner(study_path)
    command = [str(runner), "run_study.py", "--study", str(study_path),
               "--workdir", str(workdir)] + [str(item) for item in args]
    try:
        proc = subprocess.run(command, cwd=str(runner.parent.parent),
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", "%s: %s" % (type(exc).__name__, exc), command
    return proc.returncode == 0, proc.stdout, proc.stderr, command


def final_view(workdir, payload=None, since=None):
    """Completed/failed state read from disk once the process is gone (T-157).

    status.json alone can be a stale preflight snapshot; summary.json and the
    variant results are the authority on what actually happened.
    """
    workdir = Path(workdir) if workdir else None
    payload = payload or {}
    summary = _read_json(workdir / "summary.json") if workdir else None
    if summary is not None and since is not None:
        try:
            if (workdir / "summary.json").stat().st_mtime < float(since):
                summary = None
        except OSError:
            pass
    results = run_results(workdir)
    if since is not None:
        cutoff = float(since)
        results = [item for item in results
                   if Path(item.get("path", "")).is_file()
                   and Path(item["path"]).stat().st_mtime >= cutoff]
    log_path = (workdir / "run.log") if workdir else None
    orders = order_view(workdir, payload, results)
    warning = (orders or {}).get("warning") or ""
    ok = [item for item in results if str(item.get("status")) == "ok"]
    bad = [item for item in results if str(item.get("status")) not in ("ok", "skipped")]
    counts = (summary or {}).get("counts") or {}
    done = int((summary or {}).get("completed")
               or counts.get("done") or len(ok) or payload.get("done") or 0)
    failed = int((summary or {}).get("failed")
                 or counts.get("failed") or len(bad) or payload.get("failed") or 0)
    total = int((summary or {}).get("samples")
                or (done + failed + int((summary or {}).get("skipped") or 0))
                or len(results) or payload.get("total") or 0)
    wall = (summary or {}).get("wall_time")
    if wall is None and results:
        walls = [float(item.get("wall_s") or 0.0) for item in results]
        wall = max(walls) if walls else None
    if failed:
        code = None
        for item in bad:
            code = item.get("failure_code") or (item.get("error") or {}).get("code") or code
            if code:
                break
        code = code or payload.get("failure_code") or "unknown"
        title, hint = failure_text(code)
        state = "failed"
        text = ("run failed: %d/%d ok, %d failed (%s)"
                % (len(ok) or done, total, failed, title))
        if wall is not None:
            text += ", %.1f s" % float(wall)
        return {"state": state, "text": text, "done": done, "total": total,
                "failed": failed, "wall_s": wall, "failure_code": code,
                "hint": hint, "log": str(log_path) if log_path else None,
                "results": results, "summary": summary, "final": True,
                "mesh_orders": orders, "order_warning": warning}
    if ok and (summary is not None or results):
        state = "completed"
        text = ("complete: %d/%d ok" % (len(ok), total or len(ok)))
        if wall is not None:
            text += ", %.1f s" % float(wall)
        if warning:
            text += " - WARNING " + warning
        return {"state": state, "text": text, "done": done or len(ok),
                "total": total or len(ok), "failed": 0, "wall_s": wall,
                "failure_code": None, "hint": None,
                "log": str(log_path) if log_path else None,
                "results": results, "summary": summary, "final": True,
                "mesh_orders": orders, "order_warning": warning}
    state = "stalled"
    text = "run stopped without a summary"
    ran = bool(results) or bool(log_path and log_path.is_file())
    if summary is None and ran:
        text = "pilot finished but wrote no result"
    if log_path:
        text += " (log: %s)" % log_path
    return {"state": state, "text": text, "done": done, "total": total,
            "failed": failed, "wall_s": wall, "failure_code": None, "hint": None,
            "log": str(log_path) if log_path else None,
            "results": results, "summary": summary, "final": True,
            "mesh_orders": orders, "order_warning": warning}


def active_run(workdir):
    """pid of a live run in this workdir, or None (T-157 duplicate guard)."""
    workdir = Path(workdir) if workdir else None
    if not workdir:
        return None
    meta = _read_json(workdir / "run.json") or {}
    pids = [meta.get("pid")]
    lock = _read_json(workdir / "campaign" / "lock.json") or {}
    pids.append(lock.get("pid"))
    manifest = _read_json(workdir / "campaign" / "manifest.json") or {}
    pids.append(manifest.get("pid"))
    for pid in pids:
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        if pid_alive(pid):
            return pid
    return None


def pilot_gate(workdir, study_hash=None, run_dir=None, token=None):
    """(allowed, wall_s, reason) for Campaign/Optimize, by run token/workdir."""
    workdir = Path(workdir) if workdir else None
    if not workdir:
        return False, None, "Set a work directory and run a pilot first."
    result = pilot_result(workdir, run_dir, token)
    if result["found"]:
        wall = result["wall_s"] or None
        return True, wall, ("Pilot passed (%.1f s) from %s"
                            % (wall or 0.0, result["path"]))
    if result["candidates"]:
        return False, None, ("Pilot finished but wrote no passing result; looked at %s"
                             % result["candidates"][0])
    ran = any((workdir / name).is_file()
              for name in ("summary.json", "status.json", "run.log"))
    if ran:
        return False, None, ("Pilot finished but wrote no result; see the log at %s"
                             % (workdir / "run.log"))
    searched = result.get("searched") or []
    listing = ("; ".join(searched[:6]) + (" (+%d more)" % (len(searched) - 6)
                                          if len(searched) > 6 else ""))
    return False, None, ("Campaign/Optimize need a passing pilot for this study: "
                         "pilot result not found in %s" % (listing or "the run directory"))


def eta_campaign(pilot_wall_s, variants, workers, overhead=1.10):
    if not pilot_wall_s or not variants or not workers:
        return None
    return float(pilot_wall_s) * float(variants) / float(workers) * overhead


def eta_optimize(pilot_wall_s, samples, workers, verify_runs=1, overhead=1.10):
    if not pilot_wall_s or not samples or not workers:
        return None
    base = float(pilot_wall_s) * float(samples) / float(workers) * overhead
    verify = float(pilot_wall_s) * max(1, int(verify_runs)) * overhead
    return base + verify


def eta_text(seconds):
    if seconds is None:
        return "n/a"
    seconds = float(seconds)
    if seconds < 90:
        return "%d s" % round(seconds)
    if seconds < 5400:
        return "%d min" % round(seconds / 60.0)
    return "%.1f h" % (seconds / 3600.0)


def _correlation(xs, ys):
    n = len(xs)
    if n < 3 or len(ys) != n:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sx = sum((x - mx) ** 2 for x in xs) ** 0.5
    sy = sum((y - my) ** 2 for y in ys) ** 0.5
    if sx == 0 or sy == 0:
        return None
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return cov / (sx * sy)


def sampling_advisor(study, rows=None):
    """Hint: free-parameter count, recommended front size, samples and selection."""
    free = len(_active_params(study))
    if free <= 2:
        pareto, samples = 1, (24, 48)
    elif free <= 4:
        pareto, samples = 3, (48, 96)
    else:
        pareto, samples = 5, (96, 192)
    mass = [row.get("mass_kg") for row in (rows or []) if row.get("mass_kg")]
    stress = [row.get("max_stress_mpa") for row in (rows or []) if row.get("mass_kg")]
    corr = _correlation(mass, stress) if mass and stress else None
    warning = ""
    if corr is not None and abs(corr) > 0.9:
        warning = ("mass and stress correlate at %.2f: the Pareto front is likely "
                   "degenerate, so treat the 'front' as a single design." % corr)
    model = joint_model(study)
    recommend = "direct" if model == "detailed" else None
    reason = ("Joint model is Contact: the response is non-smooth, so Direct "
              "(measured row, no GP gate) is the reliable choice."
              if recommend else "")
    return {"free_parameters": free, "min_pareto_points": pareto,
            "samples": samples, "correlation": corr, "warning": warning,
            "recommend_selection": recommend, "selection_reason": reason,
            "hint": "%d free parameter(s): use min_pareto_points=%d and %d-%d samples%s."
                    % (free, pareto, samples[0], samples[1],
                       "; selection Direct recommended" if recommend else "")}


def derive_study(study, strategy, strategy_joint=None):
    """A derived study for tie/clamp; the master dict is never mutated."""
    if strategy not in STRATEGIES:
        raise ValueError("unknown joint strategy %r" % (strategy,))
    derived = json.loads(json.dumps(study or {}))
    derived["joint_model"] = strategy
    contacts = dict(derived.get("contacts") or {})
    pairs = [dict(pair) for pair in (contacts.get("pairs") or [])]
    if strategy == "detailed":
        for pair in pairs:
            pair["type"] = "contact"
    elif strategy == "tie":
        for pair in pairs:
            pair["type"] = "tie"
            pair.pop("friction", None)
    else:
        for pair in pairs:
            pair["type"] = "ignore"
            pair.pop("friction", None)
    contacts["pairs"] = pairs
    derived["contacts"] = contacts
    if strategy == "clamp":
        loads = list(derived.get("loads") or [])
        force = next((load for load in loads
                      if str(load.get("type", "")).lower() in ("force", "pressure")), None)
        if force is not None:
            target = force.get("target") or {}
            box = target.get("box") or {}
            z = box.get("z") or [0.0, 1.0]
            low = float(min(z))
            loads.append({
                "id": "CLAMP1", "name": "clamp (joint plane)", "type": "fixed",
                "target": {"kind": "box", "part": target.get("part"),
                           "box": {"x": [-1e6, 1e6], "y": [-1e6, 1e6],
                                   "z": [low - 1.0, low + 1.0]}},
                "dof": ["ux", "uy", "uz"], "value": 0.0,
                "note": "derived clamp at the joint plane"})
        derived["loads"] = loads
    derived["derived_from"] = (study or {}).get("name", "")
    derived["name"] = "%s-%s" % ((study or {}).get("name", "study"), strategy)
    return derived


def strategy_path(study_path, strategy):
    study_path = Path(study_path)
    return study_path.with_name("study-ui-%s.json" % strategy)


def write_strategy_study(study, study_path, strategy):
    """Write study-ui-<strategy>.json next to the master and return its path."""
    path = strategy_path(study_path, strategy)
    derived = derive_study(study, strategy)
    from OptiFEM.core import study as study_mod
    study_mod.atomic_write_text(path, json.dumps(derived, indent=2) + chr(10))
    return path


def run_ui_path(workdir):
    return Path(workdir) / "run_ui.json"


def write_run_ui(workdir, payload):
    path = run_ui_path(workdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(payload or {})
    data.setdefault("started_at", time.time())
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + chr(10), encoding="utf-8")
    return path


def read_run_ui(workdir):
    path = run_ui_path(workdir)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def pid_alive(pid):
    """True for a live process. T-225 smoke finding: the launcher's child
    (our own, never waited for) stays a zombie after Stop, which kept the Run
    tab 'stopping' and refused Resume; a zombie is reaped (when it is ours)
    and counted as dead."""
    if not pid:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    try:
        reaped, _status = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
            return False
    except (ChildProcessError, OSError):
        pass
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        state = Path("/proc/%d/stat" % pid).read_text().rsplit(")", 1)[1].split()[0]
        if state in ("Z", "X"):
            return False
    except (OSError, IndexError):
        pass
    return True


def status_view(payload, workdir=None):
    """Phase/progress text from a --status payload (never from log parsing)."""
    payload = payload or {}
    state = str(payload.get("state") or "unknown")
    done = int(payload.get("done") or 0)
    total = int(payload.get("total") or 0)
    failed = int(payload.get("failed") or 0)
    running = int(payload.get("running") or 0)
    pending = int(payload.get("pending") or 0)
    phase = str(payload.get("phase") or "")
    workdir = Path(workdir) if workdir else None
    if not phase and workdir:
        if (workdir / "report").is_dir() or (workdir / "export" / "report").is_dir():
            phase = "report"
        elif (workdir / "export").is_dir():
            phase = "export"
        elif (workdir / "verify").is_dir():
            phase = "verify"
        elif (workdir / "doe").is_dir():
            phase = "DOE"
        else:
            phase = "preflight"
    text = "%s%s %d/%d done" % (phase or "run", ":", done, total)
    if failed:
        text += ", %d failed" % failed
    eta = payload.get("eta_s")
    if state == "running" and eta:
        text += ", ETA %s" % eta_text(eta)
    if payload.get("exit_state") == "refused":
        # T-225: the CLI wrote an explicit refusal record.
        state = "refused"
        text = "refused: %s" % (payload.get("reason") or payload.get("error") or "")
    return {"state": state, "phase": phase or "preflight", "done": done, "total": total,
            "failed": failed, "running": running, "pending": pending,
            "eta_s": eta, "pid": payload.get("pid"), "text": text,
            "alive": bool(payload.get("alive", True)),
            "reason": payload.get("reason"), "code": payload.get("code")}


def load_optimization(workdir):
    path = Path(workdir) / "optimization.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def results_view(optimization):
    """Gate R2, chosen design, margins and front degeneracy for the Results box."""
    if not optimization:
        return {"available": False, "text": "No optimization artifact yet.",
                "can_export": False, "front": 0, "distinct": 0,
                "degenerate": False, "r2": [], "chosen": {},
                "status": None, "gate_r2": None, "selection_mode": "surrogate"}
    status = optimization.get("status")
    holdout = optimization.get("holdout") or {}
    gate = optimization.get("gate_r2")
    chosen = optimization.get("chosen") or {}
    front = optimization.get("pareto") or []
    distinct = len({(round(float(p.get("mass_kg") or 0), 12),
                     round(float(p.get("max_stress_mpa") or 0), 12)) for p in front})
    degenerate = len(front) > 0 and distinct <= 1
    rows = []
    for name in ("mass", "stress", "displacement"):
        entry = holdout.get(name) or {}
        if entry.get("r2") is not None:
            rows.append((name, float(entry["r2"]), float(entry["r2"]) >= 0.80))
    return {
        "available": True, "status": status, "gate_r2": gate, "r2": rows,
        "chosen": chosen, "front": len(front), "distinct": distinct,
        "degenerate": degenerate,
        "selection_mode": optimization.get("selection_mode") or "surrogate",
        "feasible_count": optimization.get("feasible_count"),
        # T-250 (G-127): no feasible design exports the closest design.
        "can_export": (bool(chosen) and status in ("passed", "passed_with_verification"))
        or (status == "no_feasible_design"
            and bool(optimization.get("closest") or optimization.get("candidates_scored"))),
        "text": ("front %d%s, chosen %s" % (len(front),
                                            " (degenerate)" if degenerate else "",
                                            "yes" if chosen else "no")),
    }


def convergence_view(workdir, optimization=None):
    """T-238: the Run tab's compact convergence line and its tooltip from
    <workdir>/convergence.json; {available, line, tooltip, stale, verdict}."""
    from OptiFEM.core import convergence as conv
    out = {"available": False, "line": "", "tooltip": "", "stale": False,
           "verdict": None}
    if not workdir:
        return out
    path = Path(workdir) / "convergence.json"
    payload = _read_json(path)
    if not payload:
        return out
    out.update(available=True, verdict=(payload.get("overall") or {}).get("verdict"),
               line=conv.results_line(payload), tooltip=conv.tooltip(payload))
    chosen = (optimization or {}).get("chosen") or {}
    if chosen.get("values") and payload.get("optimum_hash"):
        from OptiFEM.core import study_db
        if study_db.canonical_hash(chosen["values"]) != payload["optimum_hash"]:
            out["stale"] = True
            out["line"] = ("Convergence: for an earlier optimum (re-run "
                           "Convergence)")
    return out


def convergence_cost_text(plan):
    """One status line for a convergence plan (shown before launching)."""
    if not plan:
        return ""
    if plan.get("refuse"):
        return "Start refused (memory): %s" % compact_reason(plan.get("message") or "")
    return plan.get("cost_line") or ""


def runner_candidates(study_path=None, env=None):
    """Every launcher path we would try, in order, as (label, Path).

    T-156: an installed addon has no bundle, so the shipped cli/optifem-run
    must win over any repository path; ROOT is never FreeCAD's app data.
    """
    env = os.environ if env is None else env
    candidates = []
    override = (env or {}).get("OPTIFEM_RUNNER")
    if override:
        candidates.append(("OPTIFEM_RUNNER", Path(override)))
    if study_path:
        study = Path(study_path).resolve()
        start = study.parent if study.is_file() or study.suffix else study
        for directory in [start] + list(start.parents):
            candidates.append(("up from study: %s" % directory,
                               directory / "runner" / "optifem-run"))
    candidates.append(("addon cli", ADDON / "cli" / "optifem-run"))
    repo = ROOT / "runner" / "optifem-run"
    if repo != ADDON / "cli" / "optifem-run":
        candidates.append(("repository", repo))
    return candidates


def resolve_runner(study_path=None, env=None, must_exist=True):
    """First existing launcher, else RuntimeError listing every path tried."""
    tried = []
    seen = set()
    for label, path in runner_candidates(study_path, env):
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        tried.append("%s -> %s" % (label, path))
        if path.is_file() and os.access(str(path), os.X_OK):
            return path
    if not must_exist:
        return None
    raise RuntimeError("no OptiFEM launcher found; tried:\n  " + "\n  ".join(tried))


# ------------------------------------------------------- T-225 stop/resume
DEFAULT_TIMEOUT_MIN = 30
TIMEOUT_RANGE_MIN = (1, 600)
STOP_RECORD = "stopped.json"
CLI_STAGE = {"pilot": "campaign", "campaign": "campaign", "optimize": "optimize",
             "export": "export", "report": "report", "convergence": "convergence"}


def default_timeout_min(study):
    """Run-tab default: study.solver.timeout_s / 60, else 30 min."""
    value = ((study or {}).get("solver") or {}).get("timeout_s")
    try:
        minutes = int(round(float(value) / 60.0))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_MIN
    if minutes <= 0:
        return DEFAULT_TIMEOUT_MIN
    low, high = TIMEOUT_RANGE_MIN
    return max(low, min(high, minutes))


def with_timeout(args, seconds):
    """args with exactly one '--timeout <seconds>' (replaces an old value)."""
    out, skip = [], False
    for item in list(args or []):
        if skip:
            skip = False
            continue
        if item == "--timeout":
            skip = True
            continue
        out.append(item)
    if seconds:
        out += ["--timeout", str(int(seconds))]
    return out


def strip_flags(args, flags=("--force", "--resume")):
    return [item for item in list(args or []) if item not in flags]


def set_flag_value(args, flag, value):
    """Replace the value after `flag` (e.g. --workers after a memory cut)."""
    args = list(args or [])
    for index, item in enumerate(args[:-1]):
        if item == flag:
            args[index + 1] = str(value)
    return args


def args_from_command(command):
    """Stage args from a recorded launcher command (drops runner, script,
    --study/--workdir and --force/--resume)."""
    command = [str(item) for item in (command or [])]
    if "run_study.py" in command:
        command = command[command.index("run_study.py") + 1:]
    out, skip = [], False
    for item in command:
        if skip:
            skip = False
            continue
        if item in ("--study", "--workdir"):
            skip = True
            continue
        out.append(item)
    return strip_flags(out)


def stage_of_args(args):
    """The stage a run_study argv runs: optimize/export/report/campaign."""
    args = list(args or [])
    for flag, stage in (("--converge", "convergence"), ("--optimize", "optimize"),
                        ("--export", "export"), ("--report", "report")):
        if flag in args:
            return stage
    return "campaign" if args else None


def stop_record_path(workdir):
    return Path(workdir) / "campaign" / STOP_RECORD


def write_stop_record(workdir, record):
    path = stop_record_path(workdir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(record or {})
    data.setdefault("stopped_epoch", time.time())
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + chr(10),
                    encoding="utf-8")
    return path


def read_stop_record(workdir):
    if not workdir:
        return None
    payload = _read_json(stop_record_path(workdir))
    return payload if isinstance(payload, dict) and payload.get("stage") else None


def clear_stop_record(workdir):
    """Retire the stop record (renamed, never deleted: keeps the history)."""
    path = stop_record_path(workdir) if workdir else None
    if not path or not path.is_file():
        return None
    target = path.with_name("stopped-%d.done.json" % int(time.time() * 1000))
    try:
        path.replace(target)
    except OSError:
        return None
    return target


def read_exit_record(directory):
    if not directory:
        return None
    payload = _read_json(Path(directory) / "campaign" / "exit.json")
    return payload if isinstance(payload, dict) else None


def log_size(directory):
    try:
        return (Path(directory) / "run.log").stat().st_size
    except (OSError, TypeError):
        return 0


REASON_MARKERS = ("refused", "cannot start", "error", "failed", "traceback",
                  "exception", "not found", "locked")


def log_reason(directory, offset=0):
    """First reason line the stage wrote to run.log after `offset`."""
    try:
        with open(Path(directory) / "run.log", "rb") as handle:
            handle.seek(int(offset or 0))
            text = handle.read().decode("utf-8", "replace")
    except (OSError, TypeError, ValueError):
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        if line.startswith("run_study:") and "timeout per sample" not in line:
            return line[len("run_study:"):].strip()
    for line in lines:
        low = line.lower()
        if any(marker in low for marker in REASON_MARKERS):
            return line
    return None


def _fresh(path, since):
    try:
        return Path(path).is_file() and (
            since is None or Path(path).stat().st_mtime >= float(since) - 1.0)
    except OSError:
        return False


def stage_artifact(stage, run_dir, workdir=None, since=None):
    """The expected artefact of a finished stage, newer than its start, or
    None: study.db done rows + summary.json (pilot/campaign),
    optimization.json, export_manifest.json, report.pdf/html."""
    run_dir = Path(run_dir) if run_dir else None
    workdir = Path(workdir) if workdir else run_dir
    if run_dir is None:
        return None
    if stage in ("pilot", "campaign"):
        summary = run_dir / "summary.json"
        if not _fresh(summary, since):
            return None
        payload = _read_json(summary) or {}
        if int(payload.get("pending") or 0) or payload.get("stopped"):
            return None  # stopped or left rows pending: not complete
        done = int(db_counts(run_dir).get("done", 0))
        if not done:
            done = int(payload.get("completed") or 0)
        return summary if done else None
    if stage == "optimize":
        path = workdir / "optimization.json"
        return path if _fresh(path, since) else None
    if stage == "convergence":
        path = workdir / "convergence.json"
        return path if _fresh(path, since) else None
    if stage == "export":
        for base in (run_dir, workdir):
            path = base / "export" / "export_manifest.json"
            if _fresh(path, since):
                return path
        return None
    if stage == "report":
        for folder in (workdir / "export" / "report", workdir / "report"):
            if not folder.is_dir():
                continue
            for pattern in ("*.pdf", "*.html"):
                for path in sorted(folder.glob(pattern)):
                    if _fresh(path, since):
                        return path
        return None
    return None


def stage_outcome(stage, run_dir, workdir=None, since=None, log_offset=None):
    """Honest verdict of a stage whose process is gone (T-225).

    {state: completed|refused|failed|stopped, reason, code, artifact}. An
    explicit exit record newer than the stage start wins; otherwise
    'completed' needs the stage's artefact newer than the start, and anything
    else is 'failed' with the first reason line of run.log.
    """
    run_dir = Path(run_dir) if run_dir else None
    record = read_exit_record(run_dir)
    wanted = CLI_STAGE.get(stage, stage)
    if record and (since is None or float(record.get("finished_epoch") or 0)
                   >= float(since) - 1.0) and record.get("stage") in (None, wanted):
        state = str(record.get("state") or "failed")
        lines = [line.strip() for line in str(record.get("error") or "").splitlines()
                 if line.strip()]
        reason = record.get("reason") or (lines[0] if lines else "")
        return {"state": state, "reason": reason or "%s %s" % (stage, state),
                "code": record.get("code"), "artifact": None, "source": "exit"}
    artifact = stage_artifact(stage, run_dir, workdir, since)
    if artifact is not None:
        return {"state": "completed", "reason": None, "code": None,
                "artifact": str(artifact), "source": "artifact"}
    reason = log_reason(run_dir, log_offset or 0)
    return {"state": "failed",
            "reason": reason or "%s wrote no result" % stage,
            "code": "X005", "artifact": None, "source": "log"}


# ------------------------------------------------- resume target (T-237)
# G-118: Resume steps back to the earliest chain stage whose work is
# unfinished or incomplete instead of retrying a later stage that cannot
# succeed (export of an incomplete optimize refused again and again).
RESUME_CHAIN = ("pilot", "optimize", "export", "report")


def _mtime(path):
    try:
        return Path(path).stat().st_mtime
    except (OSError, TypeError):
        return None


def _failed_since(workdir, stage, since):
    """The reason of the stage's failure/refusal exit record when it is newer
    than ``since`` (the stage's last artefact), else None."""
    record = read_exit_record(workdir)
    if not record or record.get("stage") != CLI_STAGE.get(stage, stage):
        return None
    if str(record.get("state") or "failed") in ("completed", "done", "ok"):
        return None
    finished = float(record.get("finished_epoch") or 0)
    if since is not None and finished + 1.0 < since:
        return None
    return compact_reason(record.get("reason") or "%s failed" % stage)


def export_unfinished(workdir):
    """Why the export of ``workdir`` is unfinished, or None: the manifest is
    missing, the last export failed after it was written, or it is older
    than optimization.json (stage_artifact's artefacts)."""
    workdir = Path(workdir)
    manifest = _mtime(workdir / "export" / "export_manifest.json")
    if manifest is None:
        return "no export yet"
    failed = _failed_since(workdir, "export", manifest)
    if failed:
        return "the last export failed (%s)" % failed
    optimization = _mtime(workdir / "optimization.json")
    if optimization is not None and manifest + 1.0 < optimization:
        return "the export is older than optimization.json"
    return None


def report_unfinished(workdir):
    """Why the report of ``workdir`` is unfinished, or None (same rule,
    relative to the export manifest)."""
    workdir = Path(workdir)
    newest = None
    for folder in (workdir / "export" / "report", workdir / "report"):
        if folder.is_dir():
            for pattern in ("*.pdf", "*.html"):
                for path in folder.glob(pattern):
                    stamp = _mtime(path)
                    if stamp is not None and (newest is None or stamp > newest):
                        newest = stamp
    if newest is None:
        return "no report yet"
    failed = _failed_since(workdir, "report", newest)
    if failed:
        return "the last report failed (%s)" % failed
    manifest = _mtime(workdir / "export" / "export_manifest.json")
    if manifest is not None and newest + 1.0 < manifest:
        return "the report is older than the export"
    return None


def resume_target(stage, workdir, optimize_check):
    """The earliest chain stage at or before ``stage`` with unfinished or
    incomplete work in ``workdir`` (T-237, G-118); read-only.

    Only export and report step back (a pilot or optimize resumes as
    recorded). optimize_check(workdir) -> run_study.optimize_completeness()
    dict. Returns {stage, recorded, reason, need, error}: stage is the
    stage to resume, reason why (None when unchanged), need the short
    'what to re-run' text, error set when the check could not decide (stage
    is then the recorded one)."""
    out = {"stage": stage, "recorded": stage, "reason": None, "need": None,
           "error": None, "check": None}
    if stage not in ("export", "report") or not workdir:
        return out
    try:
        check = optimize_check(workdir)
        out["check"] = check
        if check and check.get("unfinished"):
            reason = check.get("reason") or "optimize is unfinished"
            to_run = int(check.get("to_run") or 0)
            need = ("%d optimize sample%s re-run" % (to_run, "" if to_run == 1 else "s")
                    if to_run else "optimize finished first (%s)" % reason)
            out.update(stage="optimize", reason=reason, need=need)
            return out
        if stage == "report":
            why = export_unfinished(workdir)
            if why:
                out.update(stage="export", reason=why,
                           need="a new export (%s)" % why)
    except Exception as exc:
        out.update(stage=stage, reason=None, need=None,
                   error="%s: %s" % (type(exc).__name__, exc))
    return out


def resume_target_line(target, where):
    """'Resume: 23 optimize samples are incomplete in run-test; resuming
    optimize (then export, report).'"""
    stage = target["stage"]
    rest = list(RESUME_CHAIN[RESUME_CHAIN.index(stage) + 1:]) \
        if stage in RESUME_CHAIN else []
    then = " (then %s)" % ", ".join(rest) if rest and target.get("chain") else ""
    if target.get("error"):
        return ("Resume: could not check the earlier stages in %s (%s); resuming %s "
                "as recorded." % (where, compact_reason(target["error"]),
                                  target["recorded"]))
    return "Resume: %s in %s; resuming %s%s." % (target["reason"], where, stage, then)


def resume_blocked_line(target):
    """Single-stage Export/Report whose earlier work is incomplete: what to
    do instead of launching the doomed stage."""
    return ("%s needs %s; choose %s and press Resume, or enable Full chain"
            % (target["recorded"].capitalize(), target["need"],
               target["stage"].capitalize()))


def launch_detached(study_path, workdir, args, runner=None):
    """setsid+nohup start of run_study; returns (pid, command)."""
    runner = Path(runner) if runner else resolve_runner(study_path)
    command = [str(runner), "run_study.py", "--study", str(study_path),
               "--workdir", str(workdir)] + list(args)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    log_path = workdir / "run.log"
    handle = open(log_path, "ab")
    try:
        proc = subprocess.Popen(command, cwd=str(runner.parent.parent),
                                stdout=handle,
                                stderr=subprocess.STDOUT, start_new_session=True,
                                close_fds=True)
    finally:
        handle.close()
    return proc.pid, command


def stop_workdir(workdir, runner=None):
    runner = Path(runner) if runner else resolve_runner()
    if not runner.is_file():
        return False, "launcher not found: %s" % runner
    try:
        result = subprocess.run([str(runner), "run_study.py", "--workdir", str(workdir),
                                 "--stop"], cwd=str(runner.parent.parent),
                                capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    return result.returncode == 0, result.stdout.strip() or result.stderr.strip()


def status_workdir(workdir, runner=None, timeout=20):
    runner = Path(runner) if runner else resolve_runner(must_exist=False)
    if runner is None:
        return None
    # T-157: never write into the live workdir; a stale status.json there was
    # overwriting the real run state. Read the status into a temp file instead.
    holder = tempfile.mkdtemp(prefix="optifem-status-")
    out_path = Path(holder) / "status.json"
    try:
        subprocess.run([str(runner), "run_study.py", "--workdir", str(workdir),
                        "--status", "--json-out", str(out_path)],
                       cwd=str(runner.parent.parent),
                       capture_output=True, text=True, timeout=timeout)
        if not out_path.is_file():
            return None
        try:
            return json.loads(out_path.read_text(encoding="utf-8"))
        except ValueError:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        shutil.rmtree(holder, ignore_errors=True)


__all__ = ["RESUME_CHAIN", "export_unfinished", "report_unfinished",
           "resume_target", "resume_target_line", "resume_blocked_line",
           "TERMINAL_STATES", "is_terminal", "stage_finished", "payload_alive",
           "stage_outcome", "stage_artifact", "log_reason", "read_exit_record",
           "write_stop_record", "read_stop_record", "clear_stop_record",
           "stop_record_path", "default_timeout_min", "with_timeout",
           "args_from_command", "stage_of_args", "strip_flags", "set_flag_value",
           "status_line", "chain_verdict", "min_success_fraction",
           "save_ui_settings", "load_ui_settings", "settings_path",
           "resolve_study_path", "resolve_workdir", "workdir_source",
           "inside_workdir", "short_path", "folder_name",
           "format_duration", "optimize_progress", "failure_rows",
           "recorded_versions", "pilot_result", "pilot_paths", "pilot_search",
           "run_meta",
           "diagnose_run", "elapsed_text",
           "resolve_runner", "runner_candidates", "ADDON",
           "final_view", "run_results", "active_run", "run_token",
           "archive_run_state", "db_counts", "doe_progress", "pilot_wall",
           "eta_line", "run_cli", "progress_display", "eta_left_text",
           "stage_counts", "progress_counts",
           "eta_detail",
           "preflight", "preflight_blocks", "pilot_gate", "eta_campaign",
           "apply_selection", "write_selection", "joint_model",
           "SELECTIONS", "SELECTION_TIPS",
           "eta_optimize", "eta_text", "sampling_advisor", "derive_study",
           "write_strategy_study", "strategy_path", "write_run_ui", "read_run_ui",
           "pid_alive", "status_view", "load_optimization", "results_view",
           "launch_detached", "stop_workdir", "status_workdir", "failure_text",
           "STRATEGIES", "STRATEGY_TIPS", "MODES", "STRATEGY_SHORT",
           "STRATEGY_NOTE", "CHAIN_TIP", "DOT", "compact_reason", "compact_eta",
           "compact_warning", "timeout_short", "advisor_pending",
           "advisor_short", "advisor_full"]
