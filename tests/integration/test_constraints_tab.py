"""T-154: the Constraints tab exists, is ordered last, and drives study limits."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

MATERIALS = ("# optifem-units: stress=MPa density=kg/m3\n"
             "name,E,nu,density,yield\n"
             "Alloy250,210000,0.3,7850,250\n"
             "Alloy120,70000,0.33,2700,120\n")


def _qt():
    for module in ("PySide6", "PySide2"):
        try:
            package = __import__(module, fromlist=["QtCore", "QtWidgets"])
            return package.QtCore, package.QtWidgets
        except Exception:
            continue
    return None, None


def _docks(window):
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


def write_study(tmp, limits=(5.0, 30.0)):
    payload = {
        "name": "limits-study", "schema": "optifem/study/v1",
        "base_document": "model.FCStd",
        "parameters": [{"id": "Length", "type": "continuous", "min": 10.0,
                        "max": 20.0, "active": True,
                        "binding": {"kind": "property", "object": "Pad",
                                    "property": "Length"}}],
        "parts": [{"name": "A", "material": "Alloy250", "volume_mm3": 1000.0},
                  {"name": "B", "material": "Alloy120", "volume_mm3": 500.0}],
        "materials_file": "materials.csv",
        "loads": [{"id": "FIX1", "type": "fixed",
                   "target": {"kind": "box", "part": "A",
                              "box": {"x": [-1, 1], "y": [-1, 1], "z": [-0.5, 0.5]}},
                   "dof": ["ux", "uy", "uz"], "value": 0.0}],
        "contacts": {"pairs": [], "overrides": []},
        "optimization": {"limits": {"max_displacement_mm": limits[0],
                                    "max_stress_mpa": limits[1]}},
        "mesh": {"size": 2, "order": 1}, "solver": {"timeout_s": 600},
    }
    base = Path(tmp)
    path = base / "study.json"
    path.write_text(json.dumps(payload, indent=2))
    (base / "materials.csv").write_text(MATERIALS)
    return path


class TestConstraintsTab(unittest.TestCase):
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
        cls._original_main = docks._main_window
        docks._main_window = staticmethod(lambda: cls.window)

    @classmethod
    def tearDownClass(cls):
        cls.docks._main_window = cls._original_main
        cls.window.deleteLater()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t154-tab-"))
        self.path = write_study(self.tmp)
        self._original_doc = self.docks._active_document
        study_path = str(self.path)
        workdir = str(self.tmp / "run")

        class _Doc:
            OptiFEM_StudyPath = study_path
            OptiFEM_Workdir = workdir
            FileName = str(self.tmp / "model.FCStd")
        self.docks._active_document = staticmethod(lambda: _Doc())
        self.docks._TABS.clear()
        self.docks._DOCKS.pop("dock", None)

    def tearDown(self):
        self.docks._active_document = self._original_doc

    def panel(self):
        index = self.docks._tab_for("constraints")
        tabs = self.docks._dock().widget()
        scroll = tabs.widget(index)
        widget = scroll.widget()
        return index, tabs, widget, widget.constraints_panel

    def test_titles_and_order(self):
        self.assertEqual(self.docks.TITLES["constraints"], "Constraints && Limits")
        order = list(self.docks.TAB_ORDER)
        self.assertEqual(order[-1], "constraints")
        self.assertEqual(order.index("constraints"), order.index("contacts") + 1)

    def test_tab_present_and_after_contacts(self):
        contacts_index = self.docks._tab_for("contacts")
        index, tabs, widget, panel = self.panel()
        self.assertGreaterEqual(index, 0)
        self.assertEqual(index, contacts_index + 1)
        self.assertEqual(tabs.tabText(index), "Constraints && Limits")
        self.assertEqual(widget.objectName(), "OptiFEM_ConstraintsTab")
        self.assertTrue(hasattr(panel, "disp_spin"))

    def test_each_toolbar_command_maps_to_its_own_tab(self):
        from OptiFEM.commands.panel_command import PANEL_ACTIONS
        mapping = {name: PANEL_ACTIONS[name][0] for name in
                   ("OptiFEM_EditLoads", "OptiFEM_EditContacts",
                    "OptiFEM_EditConstraints", "OptiFEM_RunStudy")}
        self.assertEqual(mapping["OptiFEM_EditLoads"], "loads")
        self.assertEqual(mapping["OptiFEM_EditContacts"], "contacts")
        self.assertEqual(mapping["OptiFEM_EditConstraints"], "constraints")
        self.assertEqual(mapping["OptiFEM_RunStudy"], "run")
        self.assertEqual(len(set(mapping.values())), 4)

    def test_constraints_tooltip_no_longer_points_at_study(self):
        from OptiFEM.commands.edit_constraints import SPEC
        self.assertNotIn("Study", SPEC.tooltip)
        self.assertIn("Constraints", SPEC.tooltip)

    def test_limits_round_trip_into_the_study(self):
        index, tabs, widget, panel = self.panel()
        panel.disp_spin.setValue(2.75)
        panel.stress_spin.setValue(145.0)
        panel.save()
        payload = json.loads(self.path.read_text())
        limits = payload["optimization"]["limits"]
        self.assertAlmostEqual(limits["max_displacement_mm"], 2.75)
        self.assertAlmostEqual(limits["max_stress_mpa"], 145.0)
        fresh = self.docks.__dict__  # keep the dock alive
        panel.load()
        self.assertAlmostEqual(panel.disp_spin.value(), 2.75)

    def test_yield_option_computes_min_yield_over_fos(self):
        index, tabs, widget, panel = self.panel()
        panel.fos_spin.setValue(2.0)
        panel.yield_check.setChecked(True)
        self.assertAlmostEqual(panel.stress_spin.value(), 60.0)   # 120 / 2
        self.assertIn("Alloy120", panel.yield_label.text())
        self.assertFalse(panel.stress_spin.isEnabled())

    def test_yield_option_refuses_without_yield(self):
        payload = json.loads(self.path.read_text())
        payload["parts"][1]["material"] = "GhostAlloy"
        self.path.write_text(json.dumps(payload, indent=2))
        index, tabs, widget, panel = self.panel()
        panel.yield_check.setChecked(True)
        self.assertFalse(panel.yield_check.isChecked())
        self.assertIn("Cannot use yield stress", panel.yield_label.text())
        self.assertTrue(panel.stress_spin.isEnabled())
        self.assertEqual(panel.stress_spin.value(), 30.0)

    def test_material_dropdown_lists_only_used_materials(self):
        index, tabs, widget, panel = self.panel()
        labels = [panel.material_combo.itemText(i)
                  for i in range(panel.material_combo.count())]
        data = [panel.material_combo.itemData(i)
                for i in range(panel.material_combo.count())]
        self.assertEqual(data[0], "min")
        self.assertIn("Governing (minimum yield)", labels[0])
        self.assertIn("Alloy250 (250 MPa)", labels)
        self.assertIn("Alloy120 (120 MPa)", labels)
        self.assertEqual(sorted(data[1:]), ["Alloy120", "Alloy250"])
        self.assertNotIn("GhostAlloy", labels)

    def test_selecting_a_material_uses_its_yield(self):
        index, tabs, widget, panel = self.panel()
        panel.yield_check.setChecked(True)
        panel.fos_spin.setValue(2.0)
        panel.material_combo.setCurrentIndex(
            panel.material_combo.findData("Alloy250"))
        self.assertAlmostEqual(panel.stress_spin.value(), 125.0)   # 250 / 2
        self.assertIn("Alloy250", panel.yield_label.text())

    def test_governing_uses_the_minimum_yield(self):
        index, tabs, widget, panel = self.panel()
        panel.yield_check.setChecked(True)
        panel.fos_spin.setValue(1.0)
        self.assertAlmostEqual(panel.stress_spin.value(), 120.0)
        self.assertIn("Alloy120", panel.yield_label.text())

    def test_yield_source_persists_and_reloads(self):
        index, tabs, widget, panel = self.panel()
        panel.yield_check.setChecked(True)
        panel.fos_spin.setValue(1.5)
        panel.material_combo.setCurrentIndex(
            panel.material_combo.findData("Alloy250"))
        panel.save()
        limits = json.loads(self.path.read_text())["optimization"]["limits"]
        self.assertEqual(limits["stress_source"],
                         {"mode": "yield", "material": "Alloy250", "fos": 1.5})
        self.assertAlmostEqual(limits["max_stress_mpa"], 250.0 / 1.5, places=3)
        self.assertAlmostEqual(limits["max_displacement_mm"],
                               panel.disp_spin.value())
        # A fresh panel restores option, material and FoS from the study.
        from OptiFEM.gui import constraints_panel
        fresh = constraints_panel.ConstraintsPanel.create(None, self.path)
        self.assertTrue(fresh.yield_check.isChecked())
        self.assertEqual(fresh.material_combo.currentData(), "Alloy250")
        self.assertAlmostEqual(fresh.fos_spin.value(), 1.5)
        self.assertAlmostEqual(fresh.stress_spin.value(), 250.0 / 1.5, places=3)

    def test_manual_save_clears_the_yield_source(self):
        index, tabs, widget, panel = self.panel()
        panel.yield_check.setChecked(True)
        panel.save()
        self.assertIn("stress_source", json.loads(self.path.read_text())
                      ["optimization"]["limits"])
        panel.yield_check.setChecked(False)
        panel.stress_spin.setValue(99.0)
        panel.save()
        limits = json.loads(self.path.read_text())["optimization"]["limits"]
        self.assertNotIn("stress_source", limits)
        self.assertAlmostEqual(limits["max_stress_mpa"], 99.0)

    def test_dropdown_refreshes_when_a_part_changes_material(self):
        index, tabs, widget, panel = self.panel()
        payload = json.loads(self.path.read_text())
        payload["parts"][1]["material"] = "Alloy250"
        self.path.write_text(json.dumps(payload, indent=2))
        panel.refresh_materials()
        data = [panel.material_combo.itemData(i)
                for i in range(panel.material_combo.count())]
        self.assertEqual(data, ["min", "Alloy250"])

    def test_missing_material_falls_back_to_governing(self):
        index, tabs, widget, panel = self.panel()
        panel.yield_check.setChecked(True)
        panel.fos_spin.setValue(1.5)
        panel.material_combo.setCurrentIndex(
            panel.material_combo.findData("Alloy250"))
        panel.save()
        payload = json.loads(self.path.read_text())
        payload["parts"][0]["material"] = "Alloy120"
        payload["parts"][1]["material"] = "Alloy120"
        self.path.write_text(json.dumps(payload, indent=2))
        from OptiFEM.gui import constraints_panel
        fresh = constraints_panel.ConstraintsPanel.create(None, self.path)
        self.assertEqual(fresh.material_combo.currentData(), "min")
        self.assertIn("no longer used", fresh.yield_label.text())

    def test_run_preflight_sees_saved_limits(self):
        from OptiFEM.gui import run_tab as logic
        index, tabs, widget, panel = self.panel()
        panel.disp_spin.setValue(4.0)
        panel.stress_spin.setValue(120.0)
        panel.save()
        rows = logic.preflight(json.loads(self.path.read_text()), self.path)
        limits = [row for row in rows if row["key"] == "limits"][0]
        self.assertEqual(limits["level"], "ok")
        self.assertIn("4", limits["text"])
        self.assertIn("120", limits["text"])


if __name__ == "__main__":
    unittest.main()
