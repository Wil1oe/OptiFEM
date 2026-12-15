"""Run tab toolbar command (T-151).

Registers a sixth dock tab with the Run tab widget. FreeCAD and Qt are imported
only when the command is activated, so importing this module stays headless.
"""

import os

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_Run",
    menu_text="Run",
    tooltip="Preflight, run, monitor and review an OptiFEM study",
    icon="run_study.svg",
)

_DOCK = {}


def _run_widget(study_path=None, workdir=None):
    from OptiFEM.gui import run_widget
    return run_widget.Run.create(None, study_path, workdir)


def open_run_tab(study_path=None, workdir=None, parent=None):
    """Create (once) and show the Run tab; returns the widget wrapper."""
    try:
        import FreeCADGui as Gui
        from PySide6 import QtCore, QtWidgets
    except Exception:
        from PySide2 import QtCore, QtWidgets
        import FreeCADGui as Gui

    widget = _run_widget(study_path, workdir)
    dock = _DOCK.get("dock")
    if dock is None:
        dock = QtWidgets.QDockWidget("OptiFEM Run", Gui.getMainWindow())
        dock.setObjectName("OptiFEM_RunDock")
        dock.setWidget(widget.widget)
        Gui.getMainWindow().addDockWidget(QtCore.Qt.RightDockWidgetArea, dock)
        _DOCK["dock"] = dock
        _DOCK["widget"] = widget
    else:
        dock.setWidget(widget.widget)
        _DOCK["widget"] = widget
    dock.show()
    dock.raise_()
    return widget


class RunCommand:
    def GetResources(self):
        return {"MenuText": SPEC.menu_text, "ToolTip": SPEC.tooltip,
                "Pixmap": SPEC.icon}

    def IsActive(self):
        return True

    def Activated(self):
        import FreeCAD
        from OptiFEM.gui import run_tab as run_logic
        document = FreeCAD.ActiveDocument
        study_path = None
        if document is not None:
            study_path = getattr(document, "OptiFEM_StudyPath", None)
            base = getattr(document, "FileName", "") or ""
            candidate = os.path.join(os.path.dirname(base), "study.json") if base else ""
            if not study_path and candidate and os.path.isfile(candidate):
                study_path = candidate
        # T-236 (G-117): one resolver for the working folder.
        workdir = run_logic.resolve_workdir(study_path, document) if study_path else None
        return open_run_tab(study_path, str(workdir) if workdir else None)


def register():
    import FreeCADGui as Gui
    Gui.addCommand(SPEC.name, RunCommand())
    return [SPEC.name]


__all__ = ["SPEC", "RunCommand", "open_run_tab", "register"]
