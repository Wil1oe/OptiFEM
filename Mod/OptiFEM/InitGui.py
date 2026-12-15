"""OptiFEM workbench registration.

Loaded only by the FreeCAD GUI. Every toolbar entry maps to a real panel tab or
dialog command with its own icon and tooltip.
"""

import os
import sys

def _locate_addon_dir():
    """Return the addon directory without assuming __file__ exists.

    FreeCAD 1.1's GUI loader may execute InitGui.py without defining __file__.
    Prefer the real file location, then the FreeCAD user Mod path, then a
    package already on sys.path.
    """
    try:
        file_path = __file__
    except NameError:
        file_path = None
    if file_path:
        return os.path.dirname(os.path.abspath(file_path))

    try:
        import FreeCAD

        user_data = FreeCAD.getUserAppDataDir()
    except Exception:
        user_data = None
    if user_data:
        candidate = os.path.join(user_data, "Mod", "OptiFEM")
        if os.path.isdir(candidate):
            return candidate

    for entry in sys.path:
        if not entry:
            continue
        candidate = os.path.join(entry, "OptiFEM")
        if os.path.isdir(candidate):
            return candidate
    return None


_ADDON_DIR = _locate_addon_dir()
if _ADDON_DIR:
    _MOD_DIR = os.path.dirname(_ADDON_DIR)
    for _path in (_MOD_DIR, _ADDON_DIR):
        if _path not in sys.path:
            sys.path.insert(0, _path)

import FreeCADGui as Gui
from FreeCADGui import Workbench

from OptiFEM import __version__
from OptiFEM.commands import COMMAND_SPECS
from OptiFEM.commands.panel_command import PANEL_ACTIONS, PanelCommand
from OptiFEM.core import logging_setup

ICON_DIR = os.path.join(_ADDON_DIR, "resources", "icons") if _ADDON_DIR else ""
WORKBENCH_ICON = os.path.join(ICON_DIR, "optifem.svg") if ICON_DIR else "optifem.svg"


def _workbench_icon():
    """Return an icon path without relying on module globals being populated.

    FreeCAD 1.1 can evaluate the workbench class while the loader is still
    building the module namespace. Keep a local fallback so Icon never raises
    NameError.
    """
    icon_dir = globals().get("ICON_DIR") or ""
    if icon_dir:
        return os.path.join(icon_dir, "optifem.svg")
    return "optifem.svg"


def _ensure_runtime():
    try:
        from OptiFEM.core import db, paths

        paths.ensure_layout()
        logging_setup.setup_logging()
        db.init_db()
    except Exception:
        # Startup must not take FreeCAD down; the S0 tests assert the happy path.
        try:
            logging_setup.get_logger("startup").exception(
                "OptiFEM GUI runtime setup failed"
            )
        except Exception:
            pass


_ensure_runtime()


# FreeCAD 1.1 may exec this file with separate globals and locals. Class-body
# lookups only see globals, so publish the module-level names before defining
# the workbench. Without this, Icon/MenuText helpers raise NameError.
globals().update(
    {_name: _value for _name, _value in list(locals().items()) if not _name.startswith("__")}
)

try:
    globals()["__version__"] = __version__
except NameError:
    globals()["__version__"] = "unknown"


class OptiFEMWorkbench(Workbench):
    """S0 workbench shell with an OptiFEM toolbar and menu."""

    MenuText = "OptiFEM"
    ToolTip = "Parametric FEA optimization"
    Icon = _workbench_icon()

    def Initialize(self):
        log = logging_setup.get_logger("ui.workbench")
        from OptiFEM.ui import docks

        # T-165: flush debounced constraint/settings saves when FreeCAD closes.
        try:
            docks.install_close_hook()
        except Exception:
            log.debug("close hook not installed", exc_info=True)

        panel_commands = list(docks.register_commands(ICON_DIR))
        registered = set(panel_commands)
        for spec in COMMAND_SPECS:
            if spec.name in registered:
                continue
            tab, message = PANEL_ACTIONS.get(spec.name, ("study", ""))
            Gui.addCommand(spec.name, PanelCommand(spec, ICON_DIR, tab, message))
            registered.add(spec.name)

        # One toolbar button per tab. A spec command carries the right tooltip
        # and tab mapping, so it wins over the panel command for the same tab;
        # without this both OptiFEM_Loads and OptiFEM_EditLoads appeared (T-154).
        button_by_tab = {}
        for spec in COMMAND_SPECS:
            tab = PANEL_ACTIONS.get(spec.name, ("study", ""))[0]
            button_by_tab.setdefault(tab, spec.name)
        panel_by_tab = {"study": "OptiFEM_Study", "parameters": "OptiFEM_Parameters",
                        "parts": "OptiFEM_Parts", "loads": "OptiFEM_Loads",
                        "contacts": "OptiFEM_Contacts"}
        for tab, name in panel_by_tab.items():
            if tab not in button_by_tab and name in registered:
                button_by_tab[tab] = name
        order = ["study", "run", "parameters", "parts", "loads", "contacts",
                 "constraints"]
        command_names = [button_by_tab[tab] for tab in order if tab in button_by_tab]
        # T-252 (F-10): 'Run study to report' sits right after the Run button.
        from OptiFEM.commands import run_to_report
        if run_to_report.SPEC.name not in registered:
            Gui.addCommand(run_to_report.SPEC.name,
                           run_to_report.RunToReportCommand(ICON_DIR))
            registered.add(run_to_report.SPEC.name)
        run_button = button_by_tab.get("run")
        at = command_names.index(run_button) + 1 if run_button in command_names \
            else len(command_names)
        command_names.insert(at, run_to_report.SPEC.name)
        self.commands = command_names
        self.appendToolbar("OptiFEM", command_names)
        self.appendMenu("OptiFEM", command_names)
        log.info("OptiFEM %s toolbar registered with %d commands", __version__,
                 len(command_names))

    def Activated(self):
        pass

    def Deactivated(self):
        pass

    def ContextMenu(self, recipient):
        pass

    def GetClassName(self):
        return "Gui::PythonWorkbench"


try:
    _registered = Gui.listWorkbenches()
except Exception:
    _registered = {}

if "OptiFEMWorkbench" not in _registered:
    Gui.addWorkbench(OptiFEMWorkbench())
