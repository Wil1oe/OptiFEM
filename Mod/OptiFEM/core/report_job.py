"""T-179 rev 3: one export -> render -> report job for the CLI and the GUI.

The button and `run_study.py --report` share this module: export only when the
manifests are missing, then render figures and build the PDF/HTML report. The
job is cancellable; cancellation kills the renderer child only.
"""

import json
import threading
from pathlib import Path

STAGE_LABELS = {
    "export": "Export",
    "figures": "Report figures",
    "paraview": "ParaView",
    "render": "Render",
    "latex": "PDF",
    "html": "HTML",
    "done": "Done",
}


class JobError(RuntimeError):
    """A report job failed with a message the panel can show verbatim."""


def resolve_paths(workdir, export_dir=None, report_dir=None):
    """(export_dir, report_dir) for a workdir; report lives under export."""
    workdir = Path(workdir)
    export_dir = Path(export_dir) if export_dir else workdir / "export"
    report_dir = Path(report_dir) if report_dir else export_dir / "report"
    return export_dir, report_dir


def export_ready(export_dir):
    """True when export_manifest.json and every VTU it lists still exist."""
    export_dir = Path(export_dir)
    manifest_path = export_dir / "export_manifest.json"
    if not manifest_path.is_file():
        return False
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return False
    entries = payload.get("vtu") or []
    if not entries:
        return False
    for item in entries:
        name = item.get("vtu") if isinstance(item, dict) else item
        if not name or not (export_dir / name).is_file():
            return False
    return True


def _default_export(study_path, workdir, export_dir):
    """The CLI's --export implementation; imported lazily (needs FreeCAD)."""
    from OptiFEM.cli.run_study import export_study
    code = export_study(study_path, workdir, export_dir)
    if code not in (0, None):
        raise JobError("export failed with exit code %s" % code)
    return code


def ensure_export(study_path, workdir, export_dir, progress=None,
                  cancel=None, export_fn=None):
    """Reuse a complete export, else run the CLI export exactly once."""
    if export_ready(export_dir):
        _emit(progress, "export", "reusing %s" % export_dir, True)
        return False
    if cancel is not None and cancel.is_set():
        _raise_cancelled()
    _emit(progress, "export", "exporting VTU/model artifacts")
    export_fn = export_fn or _default_export
    export_fn(study_path, workdir, export_dir)
    if not export_ready(export_dir):
        raise JobError("export finished but export_manifest.json/VTUs are missing")
    _emit(progress, "export", "export written", True)
    return True


def figure_entries(report_dir):
    """Every PNG under report/figures, labelled from paraview_manifest.json."""
    report_dir = Path(report_dir)
    figures_dir = report_dir / "figures"
    recorded = {}
    manifest_path = figures_dir / "paraview_manifest.json"
    if manifest_path.is_file():
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            payload = {}
        for item in payload.get("manifest") or []:
            image = item.get("image")
            if not image:
                continue
            recorded[Path(image).name] = item
    entries = []
    if not figures_dir.is_dir():
        return entries
    for path in sorted(figures_dir.glob("*.png")):
        item = recorded.get(path.name) or {}
        is_paraview = bool(item)
        entries.append({
            "name": path.name,
            "path": str(path),
            "backend": item.get("backend") or ("paraview" if is_paraview
                                               else "matplotlib"),
            "variant": item.get("variant") or ("n/a" if not is_paraview
                                               else "unknown"),
            "model": item.get("model"),
            "field": item.get("field"),
            "bytes": path.stat().st_size,
        })
    return entries


def _emit(progress, stage, message="", done=False):
    if progress is not None:
        progress(stage, message, done)


def _raise_cancelled():
    from OptiFEM.core.paraview import RenderCancelled
    raise RenderCancelled("cancelled by the operator")


def mesh_stale(study_path, workdir):
    """T-222: staleness of optimization.json against the study's mesh.

    Returns core.mesh_settings.staleness() (stale False when there is no
    study, no optimization or no known results mesh).
    """
    from OptiFEM.core import mesh_settings
    if not study_path or not workdir:
        return {"stale": False, "message": ""}
    try:
        study = json.loads(Path(study_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"stale": False, "message": ""}
    if not (Path(workdir) / "optimization.json").is_file():
        return {"stale": False, "message": ""}
    return mesh_settings.staleness(study, workdir, only="optimization.json")


def run_report(study_path, workdir, export_dir=None, report_dir=None,
               backend="auto", paraview="auto", paraview_bin=None,
               pdflatex=None, progress=None, cancel=None,
               export_fn=None, build_fn=None, ready_fn=None,
               allow_stale_mesh=False):
    """Export (only if needed), render, and build the report.

    backend="auto" means LaTeX/PDF first and HTML only after a pdflatex
    failure; the reason is returned as latex_reason for the panel.
    Results computed with another mesh than the study's are refused unless
    allow_stale_mesh is set (T-222).
    """
    if workdir is None:
        if export_dir is None:
            raise JobError("report needs --workdir or --export-dir")
        workdir = Path(export_dir).parent
    workdir = Path(workdir)
    stale = mesh_stale(study_path, workdir)
    if stale.get("stale") and not allow_stale_mesh:
        raise JobError("report refused: %s (re-run optimize, or pass "
                       "--allow-stale-mesh to report the old results)"
                       % stale["message"])
    export_dir, report_dir = resolve_paths(workdir, export_dir, report_dir)
    ready_fn = ready_fn or export_ready
    if cancel is not None and cancel.is_set():
        _raise_cancelled()
    _emit(progress, "export", "checking export manifests")
    reused = ready_fn(export_dir)
    if reused:
        _emit(progress, "export", "reusing %s" % export_dir, True)
    else:
        if export_fn is None and not study_path:
            raise JobError(
                "no export_manifest.json in %s; run --export first or pass --study"
                % export_dir)
        export_fn = export_fn or _default_export
        _emit(progress, "export", "exporting VTU/model artifacts")
        export_fn(study_path, workdir, export_dir)
        if not ready_fn(export_dir):
            raise JobError("export finished but export_manifest.json/VTUs are missing")
        _emit(progress, "export", "export written", True)

    from OptiFEM.core import report as report_mod
    if pdflatex is None:
        pdflatex = report_mod.resolve_pdflatex()
    build_fn = build_fn or report_mod.build_report
    if cancel is not None and cancel.is_set():
        _raise_cancelled()
    manifest = build_fn(export_dir, report_dir, backend=backend,
                        pdflatex=pdflatex, paraview=paraview,
                        paraview_bin=paraview_bin,
                        progress=progress, cancel=cancel)
    if not isinstance(manifest, dict):
        raise JobError("report builder returned no manifest")

    used = manifest.get("backend_used") or backend
    written = ((manifest.get(used) or {}).get("path")
               or (manifest.get("html") or {}).get("path")
               or manifest.get("tex"))
    figures = figure_entries(report_dir)
    pngs = [item for item in figures if item["name"].endswith(".png")]
    paraview_info = manifest.get("paraview") or {}
    warnings = list(paraview_info.get("problems") or [])
    for item in paraview_info.get("skipped") or []:
        warnings.append("%s %s: %s" % (item.get("model", "*"),
                                       item.get("field", ""),
                                       item.get("reason", "")))
    if not paraview_info.get("available"):
        reason = paraview_info.get("reason") or "no candidates"
        if not str(reason).startswith("ParaView unavailable inside FreeCAD:"):
            reason = "ParaView unavailable: %s" % reason
        warnings.append(str(reason))
    result = {
        "status": "done",
        "backend": used,
        "path": str(written) if written else None,
        "report_dir": str(report_dir),
        "export_dir": str(export_dir),
        "export_reused": bool(reused),
        "figure_count": len(pngs),
        "figures": figures,
        "latex_reason": manifest.get("latex_reason"),
        "warnings": warnings,
        "manifest": manifest,
        "sources": manifest.get("sources"),
    }
    _emit(progress, "done", "%s, %d figure(s)" % (used, len(pngs)), True)
    return result


class ReportTask:
    """Thread wrapper used by the Run tab; usable headless in tests."""

    def __init__(self, **kwargs):
        self.kwargs = dict(kwargs)
        self.events = []
        self.state = "idle"
        self.stage = None
        self.message = ""
        self.result = None
        self.error = None
        self.cancel_events = threading.Event()
        self.thread = None
        self._lock = threading.Lock()

    # -- progress -----------------------------------------------------
    def progress(self, stage, message="", done=False):
        with self._lock:
            self.events.append({"stage": stage, "message": message,
                                "done": bool(done)})
            self.stage = stage
            self.message = message
            if self.state == "idle":
                self.state = "running"

    def snapshot(self):
        with self._lock:
            return {"state": self.state, "stage": self.stage,
                    "message": self.message, "result": self.result,
                    "error": self.error, "events": list(self.events)}

    @property
    def running(self):
        return self.state == "running" and self.thread is not None \
            and self.thread.is_alive()

    # -- lifecycle ----------------------------------------------------
    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return self
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="optifem-report")
        self.thread.start()
        return self

    def _run(self):
        self.state = "running"
        try:
            self.result = run_report(progress=self.progress,
                                     cancel=self.cancel_events,
                                     **self.kwargs)
            self.state = "done"
        except Exception as exc:  # RenderCancelled included
            name = type(exc).__name__
            if name == "RenderCancelled":
                self.state = "cancelled"
                self.message = "cancelled; renderer stopped, FreeCAD kept"
            else:
                self.state = "failed"
                self.error = "%s: %s" % (name, exc)

    def cancel(self):
        """Ask the renderer child to stop; never signals FreeCAD."""
        self.cancel_events.set()

    def wait(self, timeout=None):
        if self.thread is not None:
            self.thread.join(timeout)
        return self.snapshot()
