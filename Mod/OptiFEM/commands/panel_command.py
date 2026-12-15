"""Real toolbar commands: each opens the panel where its action lives."""

import os

from OptiFEM.core import logging_setup


class PanelCommand:
    """Toolbar command that focuses the dock tab where its action lives."""

    def __init__(self, spec, icon_dir, tab, message=""):
        self.spec = spec
        self.icon_dir = icon_dir
        self.tab = tab
        self.message = message

    def icon_path(self):
        candidate = os.path.join(self.icon_dir, self.spec.icon) if self.icon_dir else self.spec.icon
        if os.path.isfile(candidate):
            return candidate
        fallback = os.path.join(self.icon_dir, "optifem.svg") if self.icon_dir else "optifem.svg"
        return fallback

    def GetResources(self):
        return {
            "Pixmap": self.icon_path(),
            "MenuText": self.spec.menu_text,
            "ToolTip": self.spec.tooltip,
            "Accel": "",
            "StatusTip": self.spec.tooltip,
        }

    def IsActive(self):
        return True

    def Activated(self):
        from OptiFEM.ui import docks
        docks.show_tab(self.tab)
        text = self.message or "OptiFEM: %s" % self.spec.menu_text
        try:
            logging_setup.get_logger("ui.commands").info(text)
        except Exception:
            pass


# spec name -> (dock tab, status message)
PANEL_ACTIONS = {
    "OptiFEM_EditLoads": ("loads", "OptiFEM: Loads tab - add force/weight/fixed cases."),
    "OptiFEM_EditContacts": ("contacts", "OptiFEM: Contacts tab - review contact pairs."),
    "OptiFEM_EditConstraints": ("constraints", "OptiFEM: Constraints tab - set the displacement and stress limits."),
    "OptiFEM_RunStudy": ("run", "OptiFEM: Run tab - preflight, run, monitor, review."),
    "OptiFEM_ApplyOptimum": ("study", "OptiFEM: Study tab - load an optimum and apply it."),
}
