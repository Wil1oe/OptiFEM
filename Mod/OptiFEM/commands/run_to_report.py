"""'Run study to report' toolbar/menu command (T-252, F-10).

One click: open the Run tab, select Full chain (pilot -> optimize -> export
-> report), show the existing plan/cost summary (mesh, samples, memory guard
decision, local or SSH target, estimated time) in a confirmation dialog with
Start/Cancel, then start. The Run tab does all of it
(run_widget._RunWidget.run_study_to_report): the memory guard is never
bypassed, the study is never changed, and a study that is not ready is
refused with the existing actionable preflight lines.

Importing this module needs neither FreeCAD nor Qt.
"""

import os

from OptiFEM.commands.base import CommandSpec

SPEC = CommandSpec(
    name="OptiFEM_RunToReport",
    menu_text="Run study to report",
    tooltip=("Run study to report: open the Run tab, select Full chain (pilot, "
             "optimize, export, report), show the plan and cost (mesh, samples, "
             "memory guard, target, estimated time) and start after you confirm"),
    icon="run_to_report.svg",
)

MILESTONE = "F-10"


def run_controller():
    """Show the Run tab of the OptiFEM dock and return its controller (the
    _RunWidget the dock built), or None."""
    from OptiFEM.ui import docks
    docks.show_tab("run")
    scroll = getattr(docks, "_TABS", {}).get("run")
    widget = scroll.widget() if scroll is not None else None
    return getattr(widget, "run_tab", None) if widget is not None else None


class RunToReportCommand:
    """FreeCAD command: Run tab -> Full chain -> confirm -> Start."""

    def __init__(self, icon_dir="", controller=None):
        self.icon_dir = icon_dir
        # Injectable for tests: () -> Run-tab controller.
        self.controller = controller or run_controller
        self.last_result = None

    def icon_path(self):
        candidate = os.path.join(self.icon_dir, SPEC.icon) if self.icon_dir else SPEC.icon
        if not self.icon_dir or os.path.isfile(candidate):
            return candidate
        return os.path.join(self.icon_dir, "optifem.svg")

    def GetResources(self):
        return {"Pixmap": self.icon_path(), "MenuText": SPEC.menu_text,
                "ToolTip": SPEC.tooltip, "StatusTip": SPEC.tooltip, "Accel": ""}

    def IsActive(self):
        return True

    def Activated(self):
        controller = self.controller()
        if controller is None:
            self.last_result = {"started": False,
                                "refused": ["The Run tab could not be opened."]}
            return self.last_result
        self.last_result = controller.run_study_to_report()
        return self.last_result


def register(icon_dir=""):
    import FreeCADGui as Gui
    Gui.addCommand(SPEC.name, RunToReportCommand(icon_dir))
    return [SPEC.name]


__all__ = ["SPEC", "MILESTONE", "RunToReportCommand", "run_controller", "register"]
