"""T-239: the Run tab's Offload group (offscreen, fakes for every dialog)."""

import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import mesh_settings  # noqa: E402
from OptiFEM.gui import run_tab as logic  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402
from tests.unit.test_offload import (RunnerCase, copy_study)  # noqa: E402


def _qt_available():
    for name in ("PySide6", "PySide2"):
        try:
            __import__(name)
            return True
        except Exception:
            continue
    return False


class TestOffloadSettingsKey(unittest.TestCase):
    def test_offload_state_is_whitelisted(self):
        tmp = Path(tempfile.mkdtemp(prefix="t239-ui-"))
        try:
            path = copy_study(tmp / "s")
            logic.save_ui_settings(path, {"offload_open": True, "junk": 1})
            saved = logic.load_ui_settings(path)
            self.assertTrue(saved["offload_open"])
            self.assertNotIn("junk", saved)
        finally:
            shutil.rmtree(str(tmp), ignore_errors=True)


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestOffloadGroup(FakeMeminfoMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.QtWidgets = QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="t239-widget-"))
        self.path = copy_study(self.tmp / "study")
        self.widgets = []
        self.asked = []
        mesh_settings.clear_override()

    def tearDown(self):
        for widget in self.widgets:
            widget.timer.stop()
            widget.watch_timer.stop()
            widget._settings_timer.stop()
            widget.widget.deleteLater()
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def build(self, **kwargs):
        from OptiFEM.gui import run_widget
        defaults = dict(
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kw: (4242, ["stub"]),
            mesh_confirm=lambda plan, advice: (True, False),
            mesh_bbox=lambda study, path: None,
            panel_refresh=lambda *args, **kw: [], cores=12,
            package_confirm=lambda line: self.asked.append(line) or True,
            package_save=lambda default: str(self.tmp / "saved" / Path(default).name),
            folder_confirm=lambda folder: True)
        defaults.update(kwargs)
        widget = run_widget.Run.create(None, self.path, self.tmp / "study" / "run",
                                       **defaults)
        self.widgets.append(widget)
        return widget

    def visible(self, widget, child):
        return child.isVisibleTo(widget.widget)

    def test_collapsed_by_default_and_persisted(self):
        widget = self.build()
        self.assertEqual(widget.offload_button.text(), "Offload")
        self.assertFalse(widget.offload_open())
        self.assertFalse(self.visible(widget, widget.package_button))
        widget.offload_button.click()
        self.assertTrue(self.visible(widget, widget.import_button))
        self.assertTrue(self.visible(widget, widget.offload_label))
        widget.flush_settings()
        self.assertTrue(logic.load_ui_settings(self.path)["offload_open"])
        again = self.build()
        self.assertTrue(again.offload_open())
        again.set_offload_open(False)
        again.flush_settings()
        self.assertFalse(self.build().offload_open())

    def test_buttons_text_and_width(self):
        widget = self.build()
        widget.set_offload_open(True)
        self.assertEqual(widget.package_button.text(), "Export package" + chr(0x2026))
        self.assertEqual(widget.import_button.text(), "Import results" + chr(0x2026))
        self.assertEqual(widget.offload_label.text(), "No package or import yet")
        widget.widget.adjustSize()
        self.assertLessEqual(widget.widget.minimumSizeHint().width(), 420)
        self.assertNotIn("offload_open", widget.settings())

    def test_export_package_shows_line_then_saves(self):
        widget = self.build()
        widget.chain_check.setChecked(True)
        widget.samples_spin.setValue(30)
        text = widget.export_package()
        self.assertTrue(text.startswith("Package saved: optifem-job-bamboo-joint-"), text)
        self.assertEqual(len(self.asked), 1)
        self.assertIn("pilot 1 + optimize 30", self.asked[0])
        self.assertIn("KB", self.asked[0])
        saved = list((self.tmp / "saved").glob("*.zip"))
        self.assertEqual(len(saved), 1)
        with zipfile.ZipFile(str(saved[0])) as archive:
            job = json.loads(archive.read("job.json"))
        self.assertEqual([item["stage"] for item in job["stages"]], ["pilot", "optimize"])
        self.assertEqual(job["resources"]["workers"], "auto")
        self.assertIn("Package saved", widget.offload_label.text())

    def test_export_refused_for_local_stages_and_cancel(self):
        widget = self.build()
        widget.mode_buttons["report"].setChecked(True)
        self.assertIn("Package refused", widget.export_package())
        widget.mode_buttons["optimize"].setChecked(True)
        cancel = self.build(package_confirm=lambda line: False)
        cancel.mode_buttons["optimize"].setChecked(True)
        self.assertEqual(cancel.export_package(), "Package not saved")

    def test_disabled_while_a_run_is_active(self):
        widget = self.build()
        self.assertTrue(widget.package_button.isEnabled())
        widget.state = "running"
        widget._update_folder_row()
        self.assertFalse(widget.package_button.isEnabled())
        self.assertFalse(widget.import_button.isEnabled())
        self.assertEqual(widget.package_button.toolTip(), "Not while a run is active")
        self.assertIn("not while a run is active", widget.export_package())
        widget.state = "idle"
        widget._update_folder_row()
        self.assertTrue(widget.import_button.isEnabled())


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestOffloadImportGui(FakeMeminfoMixin, RunnerCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_import_switches_the_folder(self):
        runner, state = self.start(self.simulate)
        runner.run_plan(state)
        zip_path = self.job_dir / "optifem-results-tok1.zip"
        from OptiFEM.gui import run_widget
        widget = run_widget.Run.create(
            None, self.study, self.study.parent / "run",
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kw: (4242, ["stub"]),
            mesh_confirm=lambda plan, advice: (True, False),
            mesh_bbox=lambda study, path: None,
            panel_refresh=lambda *args, **kw: [], cores=12,
            import_dialog=lambda start: str(zip_path),
            folder_confirm=lambda folder: True)
        try:
            text = widget.import_results()
            self.assertTrue(text.startswith("Imported run-offload-tok1: completed"), text)
            self.assertEqual(Path(widget.workdir).name, "run-offload-tok1")
            self.assertEqual(Path(logic.load_ui_settings(self.study)["workdir"]).name,
                             "run-offload-tok1")
            again = widget.import_results()
            self.assertIn("Import refused", again)
            self.assertIn("never overwritten", widget.offload_label.toolTip())
        finally:
            widget.timer.stop()
            widget.watch_timer.stop()
            widget._settings_timer.stop()
            widget.widget.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
