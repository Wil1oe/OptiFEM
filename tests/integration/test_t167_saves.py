"""T-167: controller saves keep limits; settings resolve the active study."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

FIXTURE = ROOT / "tests" / "fixtures" / "study_small" / "study.json"


class TestControllerSave(unittest.TestCase):
    def setUp(self):
        from OptiFEM.ui import model
        self.model = model
        self.tmp = Path(tempfile.mkdtemp(prefix="t167-ctrl-"))
        self.path = self.tmp / "study.json"
        payload = json.loads(FIXTURE.read_text())
        self.limits = {"max_displacement_mm": 1.25, "max_stress_mpa": 166.6667,
                       "stress_source": {"mode": "yield",
                                         "material": "Alloy250", "fos": 1.5}}
        payload["optimization"] = {"limits": self.limits}
        self.path.write_text(json.dumps(payload, indent=2))

    def test_controller_save_keeps_saved_limits(self):
        controller = self.model.StudyController()
        controller.state.path = str(self.path)
        controller.save(self.path)
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["optimization"]["limits"], self.limits)

    def test_controller_save_returns_the_merged_study(self):
        controller = self.model.StudyController()
        controller.state.path = str(self.path)
        returned = controller.save(self.path)
        self.assertEqual(returned["optimization"]["limits"], self.limits)

    def test_autosave_path_uses_the_same_writer(self):
        from OptiFEM.ui import panels  # noqa: F401  (autosave lives with the panel)
        controller = self.model.StudyController()
        controller.state.path = str(self.path)
        # The panel autosave calls controller.save; calling it twice must keep
        # the limits both times.
        controller.save(self.path)
        controller.save(self.path)
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["optimization"]["limits"]["max_stress_mpa"],
                         166.6667)


class TestSettingsResolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from OptiFEM.gui import run_widget
        _core, QtWidgets, _gui = run_widget._qt()
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        from OptiFEM.gui import run_widget
        self.run_widget = run_widget
        self.tmp = Path(tempfile.mkdtemp(prefix="t167-settings-"))
        self.study = self.tmp / "study.json"
        payload = json.loads(FIXTURE.read_text())
        payload["optimization"] = {"limits": {"max_displacement_mm": 5.0,
                                              "max_stress_mpa": 30.0}}
        self.study.write_text(json.dumps(payload, indent=2))

    def test_settings_are_written_without_an_explicit_path(self):
        widget = self.run_widget.Run.create(None, None, self.tmp / "run",
                                               status_fn=lambda *a, **k: None)
        widget.watch_timer.stop()
        with mock.patch.object(widget.logic if hasattr(widget, "logic") else self.run_widget.logic,
                               "resolve_study_path", return_value=self.study):
            widget.samples_spin.setValue(48)
            widget.flush_settings()
        settings_file = self.tmp / "study-ui-settings.json"
        self.assertTrue(settings_file.is_file(), "settings file missing")
        self.assertEqual(json.loads(settings_file.read_text())["samples"], 48)

    def test_settings_restore_on_attach_from_the_resolved_path(self):
        settings_file = self.tmp / "study-ui-settings.json"
        settings_file.write_text(json.dumps({"samples": 33, "workers": 2,
                                             "seed": 5, "full_chain": False}))
        widget = self.run_widget.Run.create(None, self.study, self.tmp / "run",
                                               status_fn=lambda *a, **k: None)
        widget.watch_timer.stop()
        self.assertEqual(widget.samples_spin.value(), 33)
        self.assertEqual(widget.workers_spin.value(), 2)
        self.assertEqual(widget.seed_spin.value(), 5)


if __name__ == "__main__":
    unittest.main()
