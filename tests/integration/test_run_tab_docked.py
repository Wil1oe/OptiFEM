"""T-153: the Run tab is a first-class dock tab, not a floating widget."""

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def _qt():
    for module in ("PySide6", "PySide2"):
        try:
            package = __import__(module, fromlist=["QtCore", "QtWidgets"])
            return package.QtCore, package.QtWidgets
        except Exception:
            continue
    return None, None


def _docks(window):
    """Import OptiFEM.ui.docks; stub FreeCADGui when the host has no GUI module.

    The dock only needs FreeCADGui.getMainWindow(); a console FreeCAD has no
    GUI, so the test supplies a stand-in rather than skipping the wiring.
    """
    try:
        import FreeCADGui  # noqa: F401
    except Exception:
        import types
        stub = types.ModuleType("FreeCADGui")
        stub.getMainWindow = lambda: window
        stub.addDockWidget = lambda *args, **kwargs: None
        sys.modules["FreeCADGui"] = stub
    try:
        from OptiFEM.ui import docks
        return docks
    except Exception:
        return None


class TestRunDocked(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.QtCore, cls.QtWidgets = _qt()
        if cls.QtWidgets is None:
            raise unittest.SkipTest("no Qt bindings available")
        cls.app = cls.QtWidgets.QApplication.instance() or cls.QtWidgets.QApplication([])
        cls.window = cls.QtWidgets.QMainWindow()
        docks = _docks(cls.window)
        if docks is None:
            raise unittest.SkipTest("OptiFEM.ui.docks is not importable here")
        cls.docks = docks
        # Headless runs have no main window; give the dock one to attach to.
        cls._original_main = docks._main_window
        docks._main_window = staticmethod(lambda: cls.window)
        cls._original_doc = docks._active_document
        class _Doc:
            OptiFEM_StudyPath = None
            OptiFEM_Workdir = None
            FileName = ""
        docks._active_document = staticmethod(lambda: _Doc())

    @classmethod
    def tearDownClass(cls):
        cls.docks._main_window = cls._original_main
        cls.docks._active_document = cls._original_doc
        cls.window.deleteLater()

    def setUp(self):
        self.docks._TABS.clear()
        self.docks._DOCKS.pop("dock", None)

    def test_titles_include_run_after_study(self):
        self.assertEqual(self.docks.TITLES.get("run"), "Run")
        order = list(self.docks.TAB_ORDER)
        self.assertEqual(order.index("run"), order.index("study") + 1)

    def test_tab_for_run_returns_scroll_area_with_run_widget(self):
        index = self.docks._tab_for("run")
        self.assertGreaterEqual(index, 0)
        tabs = self.docks._dock().widget()
        self.assertEqual(tabs.tabText(index), "Run")
        scroll = tabs.widget(index)
        self.assertIsInstance(scroll, self.QtWidgets.QScrollArea)
        inner = scroll.widget()
        self.assertEqual(inner.objectName(), "OptiFEM_Run")
        controller = getattr(inner, "run_tab", None)
        self.assertIsNotNone(controller, "dock widget lost its Run controller")
        self.assertTrue(hasattr(controller, "start_button"))
        self.assertTrue(hasattr(controller, "preflight_list"))
        self.assertTrue(hasattr(controller, "selection_combo"))

    def test_run_tab_is_inserted_directly_after_study(self):
        study_index = self.docks._tab_for("study")
        run_index = self.docks._tab_for("run")
        self.assertEqual(run_index, study_index + 1)

    def test_show_tab_run_raises_the_dock(self):
        self.docks.show_tab("run")
        dock = self.docks._dock()
        self.assertTrue(dock.isVisible() or dock.widget().currentIndex() >= 0)
        self.assertEqual(dock.widget().tabText(dock.widget().currentIndex()), "Run")

    def test_toolbar_command_maps_to_the_run_tab(self):
        from OptiFEM.commands.panel_command import PANEL_ACTIONS
        tab, message = PANEL_ACTIONS["OptiFEM_RunStudy"]
        self.assertEqual(tab, "run")
        self.assertIn("Run tab", message)


if __name__ == "__main__":
    unittest.main()
