"""T-165: constraints and run settings auto-save with a short debounce."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

MATERIALS = ("# optifem-units: stress=MPa density=kg/m3\n"
             "name,E,nu,density,yield\nAlloy250,210000,0.3,7850,250\n")

STUDY = {
    "name": "autosave", "schema": "optifem/study/v1",
    "base_document": "model.FCStd",
    "parameters": [{"id": "Length", "type": "continuous", "min": 10.0,
                    "max": 20.0, "active": True,
                    "binding": {"kind": "property", "object": "Pad",
                                "property": "Length"}}],
    "parts": [{"name": "Bracket", "material": "Alloy250", "volume_mm3": 1000.0}],
    "materials_file": "materials.csv",
    "loads": [{"id": "FIX1", "name": "base", "type": "fixed",
               "target": {"kind": "box", "part": "Bracket",
                          "box": {"x": [-1, 1], "y": [-1, 1], "z": [-0.5, 0.5]}},
               "dof": ["ux", "uy", "uz"], "value": 0.0}],
    "contacts": {"pairs": [], "overrides": []},
    "optimization": {"limits": {"max_displacement_mm": 5.0, "max_stress_mpa": 30.0}},
    "mesh": {"size": 2, "order": 1}, "solver": {"timeout_s": 600},
}


APP = None


def wait_for(predicate, timeout=2.0):
    """Spin the Qt event loop so the debounce timer can fire."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if APP is not None:
            APP.processEvents()
        if predicate():
            return True
        time.sleep(0.05)
    return False


class TestAutosave(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from OptiFEM.gui import run_widget
        _core, QtWidgets, _gui = run_widget._qt()
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        global APP
        APP = cls.app

    def setUp(self):
        from OptiFEM.gui import run_widget
        self.tmp = Path(tempfile.mkdtemp(prefix="t165-auto-"))
        (self.tmp / "materials.csv").write_text(MATERIALS)
        self.path = self.tmp / "study.json"
        self.path.write_text(json.dumps(STUDY, indent=2))
        self.workdir = self.tmp / "run"
        self.workdir.mkdir()

    def limits(self):
        return json.loads(self.path.read_text())["optimization"]["limits"]

    def test_constraints_autosave_after_change(self):
        from OptiFEM.gui import constraints_panel
        panel = constraints_panel.ConstraintsPanel.create(None, self.path)
        panel.disp_spin.setValue(2.25)
        self.assertTrue(wait_for(lambda: self.limits().get("max_displacement_mm") == 2.25),
                        self.limits())

    def test_constraints_flush_is_immediate(self):
        from OptiFEM.gui import constraints_panel
        panel = constraints_panel.ConstraintsPanel.create(None, self.path)
        panel.disp_spin.setValue(3.5)
        panel.flush()
        self.assertEqual(self.limits()["max_displacement_mm"], 3.5)

    def test_yield_option_autosaves(self):
        from OptiFEM.gui import constraints_panel
        panel = constraints_panel.ConstraintsPanel.create(None, self.path)
        panel.yield_check.setChecked(True)
        panel.fos_spin.setValue(2.0)
        self.assertTrue(wait_for(
            lambda: (self.limits().get("stress_source") or {}).get("fos") == 2.0),
            self.limits())

    def test_run_settings_autosave(self):
        from OptiFEM.gui import run_widget
        widget = run_widget.Run.create(None, self.path, self.workdir,
                                         status_fn=lambda *a, **k: None)
        widget.watch_timer.stop()
        widget.samples_spin.setValue(48)
        settings_file = self.tmp / "study-ui-settings.json"
        self.assertTrue(wait_for(lambda: settings_file.is_file()
                                 and json.loads(settings_file.read_text())["samples"] == 48),
                        settings_file.read_text() if settings_file.is_file() else "missing")

    def test_flush_settings_is_immediate(self):
        from OptiFEM.gui import run_widget
        widget = run_widget.Run.create(None, self.path, self.workdir,
                                         status_fn=lambda *a, **k: None)
        widget.watch_timer.stop()
        widget.workers_spin.setValue(3)
        widget.flush_settings()
        stored = json.loads((self.tmp / "study-ui-settings.json").read_text())
        self.assertEqual(stored["workers"], 3)


if __name__ == "__main__":
    unittest.main()
