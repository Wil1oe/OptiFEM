"""T-215 panel refresh hook: after Restore original parameters rewrites
study.json, every open OptiFEM panel that shows study values re-reads it
from disk.

Duck-typed over the dock tabs so it needs no FreeCAD GUI in tests; returns
the names of the panels it refreshed.
"""

import os


def _same(first, second):
    if not first or not second:
        return False
    return os.path.realpath(str(first)) == os.path.realpath(str(second))


def _tabs(docks_module=None):
    if docks_module is None:
        try:
            from OptiFEM.ui import docks as docks_module
        except Exception:  # no FreeCAD GUI: nothing is open
            return {}
    return dict(getattr(docks_module, "_TABS", {}) or {})


def _reload_study_panel(panel, study_path):
    controller = getattr(panel, "controller", None)
    state = getattr(controller, "state", None)
    if state is None or not _same(getattr(state, "path", None), study_path):
        return False
    panel._suppress_autosave = True
    try:
        controller.load(str(study_path), panel.parameters, panel.parts,
                        panel.loads, panel.contacts)
    finally:
        panel._suppress_autosave = False
    timer = getattr(panel, "_autosave", None)
    if timer is not None and hasattr(timer, "stop"):
        timer.stop()  # a pending autosave must not write the old values back
    panel._dirty = False
    if hasattr(panel, "_revision_snapshot"):
        panel._revisions = panel._revision_snapshot()
    if hasattr(panel, "_refresh_fields"):
        panel._refresh_fields()
    status = getattr(panel, "status", None)
    if status is not None and hasattr(status, "setText"):
        status.setText("reloaded %s after Restore original parameters"
                       % study_path)
    return True


def refresh_open_panels(study_path, docks_module=None, skip=None):
    """Re-read study.json in the open Study, Parameters and Constraints tabs."""
    refreshed = []
    # The Study tab reloads the shared controllers, so it goes first and the
    # Parameters/Parts tabs then redraw from the reloaded state.
    tabs = sorted(_tabs(docks_module).items(),
                  key=lambda item: (item[0] != "study", item[0]))
    for key, scroll in tabs:
        try:
            widget = scroll.widget() if hasattr(scroll, "widget") else scroll
        except Exception:
            continue
        if widget is None or (skip is not None and (
                widget is skip or getattr(widget, "run_tab", None) is skip)):
            continue
        try:
            constraints = getattr(widget, "constraints_panel", None)
            if constraints is not None:
                if _same(getattr(constraints, "study_path", None), study_path):
                    constraints.load()
                    refreshed.append(key)
                continue
            controller = getattr(widget, "run_tab", None)
            if controller is not None:
                controller.refresh_from_disk(force=True)
                refreshed.append(key)
                continue
            if hasattr(widget, "_refresh_fields") and hasattr(widget,
                                                              "controller"):
                if _reload_study_panel(widget, study_path):
                    refreshed.append(key)
                continue
            if hasattr(widget, "refresh") and hasattr(widget, "controller"):
                widget.refresh()
                refreshed.append(key)
        except Exception:
            continue
    return refreshed
