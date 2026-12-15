"""Tabbed dock and workbench commands for the S2 UI slice.

One dock with three tabs keeps every panel reachable at 1080p; each panel is
wrapped in a scroll area so long tables never push the dock off-screen.
Imported only from InitGui.
"""

import os

import FreeCADGui as Gui

try:
    from PySide6 import QtCore, QtWidgets
except Exception:  # pragma: no cover
    from PySide2 import QtCore, QtWidgets

from OptiFEM.ui import contacts_model, model, panels

_DOCKS = {}
_COMMANDS = {}
_TABS = {}
TITLES = {"study": "Study", "run": "Run", "parameters": "Parameters",
          "parts": "Parts && Materials", "loads": "Loads",
          "contacts": "Contacts", "constraints": "Constraints && Limits"}
# Dock tab order; Run sits after Study and Constraints comes last (T-153/154).
TAB_ORDER = ("study", "run", "parameters", "parts", "loads", "contacts",
             "constraints")


def _main_window():
    return Gui.getMainWindow()


def _dock():
    dock = _DOCKS.get("dock")
    if dock is not None:
        return dock
    dock = QtWidgets.QDockWidget("OptiFEM", _main_window())
    dock.setObjectName("OptiFEM_Dock")
    dock.setAllowedAreas(QtCore.Qt.LeftDockWidgetArea | QtCore.Qt.RightDockWidgetArea)
    tabs = QtWidgets.QTabWidget()
    tabs.setDocumentMode(True)
    dock.setWidget(tabs)
    dock.setMinimumWidth(460)
    _DOCKS["dock"] = dock
    _main_window().addDockWidget(QtCore.Qt.RightDockWidgetArea, dock)
    return dock


def _active_document():
    try:
        return Gui.activeDocument().Document
    except Exception:
        import FreeCAD
        return FreeCAD.ActiveDocument


def _controllers():
    controllers = _DOCKS.setdefault("_controllers", {})
    if "parameters" not in controllers:
        controllers["parameters"] = model.ParametersController(_active_document())
    if "materials" not in controllers:
        controllers["materials"] = model.MaterialsController()
    if "parts" not in controllers:
        controllers["parts"] = model.PartsController(controllers["materials"])
    if "study" not in controllers:
        controllers["study"] = model.StudyController()
    if "loads" not in controllers:
        controllers["loads"] = model.LoadController()
    if "contacts" not in controllers:
        controllers["contacts"] = contacts_model.ContactsController()
    return controllers


def _study_paths(document=None):
    """(study_path, workdir) for the active document, if it has a study.

    T-236 (G-117): the workdir comes from run_tab.resolve_workdir() (the
    study's saved study-ui-settings.json 'workdir', then the document's
    OptiFEM_Workdir, then <study folder>/run), never a bare <study>/run."""
    from OptiFEM.gui import run_tab as run_logic
    document = document if document is not None else _active_document()
    study_path = None
    if document is not None:
        study_path = getattr(document, "OptiFEM_StudyPath", None)
        if not study_path:
            base = getattr(document, "FileName", "") or ""
            candidate = os.path.join(os.path.dirname(base), "study.json") if base else ""
            if candidate and os.path.isfile(candidate):
                study_path = candidate
    workdir = run_logic.resolve_workdir(study_path, document) if study_path else None
    return study_path, (str(workdir) if workdir else None)


def _build_panel(key):
    controllers = _controllers()
    if key == "constraints":
        from OptiFEM.gui import constraints_panel
        study_path, _workdir = _study_paths()
        wrapper = constraints_panel.ConstraintsPanel.create(None, study_path)
        wrapper.widget.constraints_panel = wrapper
        return wrapper.widget
    if key == "run":
        from OptiFEM.gui import run_widget
        study_path, workdir = _study_paths()
        wrapper = run_widget.Run.create(None, study_path, workdir)
        widget = wrapper.widget
        widget.setObjectName("OptiFEM_Run")
        # Keep the controller reachable from the Qt widget that owns it, so the
        # dock (and tests) can drive Start/Stop without re-instantiating it.
        widget.run_tab = wrapper
        return widget
    if key == "study":
        return panels.StudyPanel(controllers["study"], controllers["parameters"],
                                 controllers["parts"], controllers["loads"],
                                 controllers["contacts"])
    if key == "parameters":
        return panels.ParametersPanel(controllers["parameters"], _active_document())
    if key == "loads":
        return panels.LoadsPanel(controllers["loads"], _active_document())
    if key == "contacts":
        return panels.ContactsPanel(controllers["contacts"], _active_document())
    return panels.PartsPanel(controllers["parts"], _active_document(),
                             controllers["materials"])


def _tab_index_for(key, tabs):
    """Insertion index that keeps TAB_ORDER (Run directly after Study)."""
    try:
        wanted = TAB_ORDER.index(key)
    except ValueError:
        return tabs.count()
    index = 0
    for position in range(tabs.count()):
        name = None
        for candidate, title in TITLES.items():
            if tabs.tabText(position) == title:
                name = candidate
                break
        if name in TAB_ORDER and TAB_ORDER.index(name) < wanted:
            index = position + 1
    return index


def _tab_for(key):
    dock = _dock()
    tabs = dock.widget()
    scroll = _TABS.get(key)
    if scroll is None:
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(_build_panel(key))
        scroll.setObjectName("OptiFEM_Tab_%s" % key)
        tabs.insertTab(_tab_index_for(key, tabs), scroll, TITLES[key])
        _TABS[key] = scroll
    return tabs.indexOf(scroll)


_CLOSE_FILTERS = []


def flush_pending_saves():
    """Flush debounced constraints/settings writes (T-165, FreeCAD close)."""
    flushed = []
    for key, scroll in list(_TABS.items()):
        widget = scroll.widget()
        panel = getattr(widget, "constraints_panel", None)
        if panel is not None and hasattr(panel, "flush"):
            try:
                panel.flush()
                flushed.append("constraints")
            except Exception:
                pass
        controller = getattr(widget, "run_tab", None)
        if controller is not None and hasattr(controller, "flush_settings"):
            try:
                controller.flush_settings()
                flushed.append("settings")
            except Exception:
                pass
    return flushed


def install_close_hook():
    """Flush pending saves when the FreeCAD main window closes (T-165)."""
    try:
        QtCore, QtWidgets = _qt()
        from FreeCADGui import getMainWindow
        window = getMainWindow()
    except Exception:
        return False
    if window is None:
        return False

    class _CloseFilter(QtCore.QObject):
        def eventFilter(self, obj, event):
            if event.type() == QtCore.QEvent.Close:
                flush_pending_saves()
            return False

    guard = _CloseFilter(window)
    window.installEventFilter(guard)
    _CLOSE_FILTERS.append(guard)
    return True


def show_tab(key):
    dock = _dock()
    dock.widget().setCurrentIndex(_tab_for(key))
    dock.show()
    dock.raise_()
    # T-156: returning to the Run tab re-reads the study and its sidecars, so
    # limits/parts edits made in another tab are visible immediately.
    scroll = _TABS.get(key)
    panel = getattr(scroll.widget(), "constraints_panel", None) if scroll else None
    if panel is not None:
        # T-164: re-read study.json by mtime so limits show the file's values.
        panel.reload_if_changed()
    controller = getattr(scroll.widget(), "run_tab", None) if scroll else None
    if controller is not None:
        # T-236: follow the active study and its saved working folder first.
        if hasattr(controller, "follow_active_study"):
            controller.follow_active_study()
        controller.refresh_from_disk()
        # T-164: one gate refresh for tab show.
        controller.refresh_gate_state()


class _ShowPanelCommand:
    def __init__(self, key, title, icon_dir="", icon="optifem.svg"):
        self.key = key
        self.title = title
        self.icon = os.path.join(icon_dir, icon) if icon_dir else icon

    def GetResources(self):
        return {"MenuText": self.title, "ToolTip": "Open the %s tab" % self.title,
                "Pixmap": self.icon}

    def IsActive(self):
        return True

    def Activated(self):
        show_tab(self.key)


def show_study_panel():
    show_tab("study")
    return _TABS.get("study")


def show_parameters_panel():
    show_tab("parameters")
    return _TABS.get("parameters")


def show_parts_panel():
    show_tab("parts")
    return _TABS.get("parts")


def show_run_panel():
    show_tab("run")
    return _TABS.get("run")


def show_constraints_panel():
    show_tab("constraints")
    return _TABS.get("constraints")


PANEL_ICONS = {"study": "new_study.svg", "run": "run_study.svg",
               "parameters": "edit_parameters.svg",
               "parts": "edit_parts.svg", "loads": "edit_loads.svg",
               "contacts": "edit_contacts.svg"}


def register_commands(icon_dir=""):
    for key in model.PANEL_TABS:
        name = "OptiFEM_%s" % key.capitalize()
        icon = PANEL_ICONS.get(key, "optifem.svg")
        Gui.addCommand(name, _ShowPanelCommand(key, TITLES[key], icon_dir, icon))
        _COMMANDS[name] = TITLES[key]
    _COMMANDS["OptiFEM_Parts"] = TITLES["parts"]
    return list(_COMMANDS)


__all__ = ["register_commands", "show_tab", "show_study_panel",
           "show_parameters_panel", "show_parts_panel", "TITLES"]
