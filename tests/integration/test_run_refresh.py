"""T-156: the Run tab re-reads the study and its sidecars, without killing a run."""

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


def payload(**overrides):
    base = {
        "name": "refresh-study", "schema": "optifem/study/v1",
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
        "optimization": {"limits": {"max_displacement_mm": 5.0,
                                    "max_stress_mpa": 30.0}},
        "mesh": {"size": 2, "order": 1}, "solver": {"timeout_s": 600},
    }
    base.update(overrides)
    return base


def write_study(tmp, data):
    base = Path(tmp)
    (base / "materials.csv").write_text(MATERIALS)
    path = base / "study.json"
    path.write_text(json.dumps(data, indent=2))
    return path


class TestRunRefresh(unittest.TestCase):
    def setUp(self):
        from OptiFEM.gui import run_widget
        self.tmp = Path(tempfile.mkdtemp(prefix="t156-refresh-"))
        self.path = write_study(self.tmp, payload())
        self.widget = run_widget.Run.create(None, self.path)
        self.widget.watch_timer.stop()
        self.baseline = self.widget.refresh_count

    def rewrite(self, **overrides):
        data = json.loads(self.path.read_text())
        data.update(overrides)
        self.path.write_text(json.dumps(data, indent=2))

    def test_loads_limits_and_joint_on_attach(self):
        self.assertIn("5 mm", self.widget.limits_label.text())
        self.assertIn("30 MPa", self.widget.limits_label.text())
        self.assertIn("Joint model: detailed", self.widget.joint_label.text())

    def test_refresh_on_limits_change(self):
        self.rewrite(optimization={"limits": {"max_displacement_mm": 2.5,
                                              "max_stress_mpa": 180.0}})
        self.assertTrue(self.widget.check_study_changes())
        self.assertIn("2.5 mm", self.widget.limits_label.text())
        self.assertIn("180 MPa", self.widget.limits_label.text())
        self.assertEqual(self.widget.refresh_count - self.baseline, 1)

    def test_refresh_on_parts_and_material_change(self):
        data = json.loads(self.path.read_text())
        data["contacts"] = {"pairs": [{"type": "contact"}], "overrides": []}
        data["parts"][0]["material"] = "Alloy120"
        self.path.write_text(json.dumps(data, indent=2))
        self.assertTrue(self.widget.check_study_changes())
        self.assertIn("Joint model: detailed", self.widget.joint_label.text())
        self.assertIn("1 contact pair", self.widget.joint_label.text())
        self.assertEqual(self.widget.refresh_count - self.baseline, 1)

    def test_materials_csv_edit_refreshes(self):
        (self.tmp / "materials.csv").write_text(
            MATERIALS.replace("Alloy250,210000,0.3,7850,250", "Alloy250,210000,0.3,7850,300"))
        self.assertTrue(self.widget.check_study_changes())

    def test_running_job_keeps_status_and_progress(self):
        self.widget.state = "running"
        self.widget.pid = 4242
        self.widget.status_label.setText("Started (pid 4242)")
        self.rewrite(optimization={"limits": {"max_displacement_mm": 1.0,
                                              "max_stress_mpa": 90.0}})
        self.assertTrue(self.widget.check_study_changes())
        self.assertEqual(self.widget.state, "running")
        self.assertEqual(self.widget.pid, 4242)
        self.assertEqual(self.widget.status_label.text(), "Started (pid 4242)")
        self.assertIn("1 mm", self.widget.limits_label.text())

    def test_idle_tab_does_not_refresh_in_a_loop(self):
        self.assertFalse(self.widget.check_study_changes())
        self.assertFalse(self.widget.check_study_changes())
        self.assertEqual(self.widget.refresh_count, self.baseline)

    def test_debounce_is_one_refresh_per_change(self):
        self.rewrite(optimization={"limits": {"max_displacement_mm": 3.0,
                                              "max_stress_mpa": 40.0}})
        self.assertTrue(self.widget.check_study_changes())
        self.assertFalse(self.widget.check_study_changes())
        self.assertEqual(self.widget.refresh_count - self.baseline, 1)

    def test_returning_to_the_tab_forces_a_refresh(self):
        self.rewrite(optimization={"limits": {"max_displacement_mm": 7.0,
                                              "max_stress_mpa": 20.0}})
        self.assertTrue(self.widget.refresh_from_disk(force=True))
        self.assertIn("7 mm", self.widget.limits_label.text())


if __name__ == "__main__":
    unittest.main()
