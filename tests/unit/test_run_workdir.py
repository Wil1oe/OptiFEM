"""T-236 (G-117) Run tab working folder: one resolver, containment, visibility.

Operator case (2026-11-16): after a FreeCAD restart the Run tab used
<study>/run (an old copied run whose run_ui.json points to a folder outside)
instead of the saved study-ui-settings.json workdir (run-test), and Resume
launched a stage in that outside folder. These tests rebuild that layout in
a temp folder; GUI-model tests use a fake launcher (sleeping python
processes) and fake records. Nothing is solved and FreeCAD is not launched.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.gui import run_tab as logic  # noqa: E402


def _qt_available():
    for name in ("PySide6", "PySide2"):
        try:
            __import__(name)
            return True
        except Exception:
            continue
    return False


def operator_copy(root):
    """The operator's folder layout: study + settings (workdir=run-test), a
    run-test run stopped in export, and a stale run/ whose run_ui.json points
    to an outside folder with a 'report' chain record."""
    from tests.unit.test_run_tab import study as make_study, write_study
    root = Path(root)
    copy = root / "copy"
    copy.mkdir(parents=True)
    study_path = write_study(copy, make_study())
    run_test = copy / "run-test"
    (run_test / "campaign").mkdir(parents=True)
    (run_test / "optimization.json").write_text(json.dumps(
        {"status": "passed", "selection_mode": "direct"}))
    outside = root / "optifem-test" / "run"
    outside.mkdir(parents=True)
    settings = {"samples": 24, "workers": 4, "seed": 0, "mode": "full",
                "strategy": "detailed", "selection": "direct",
                "full_chain": True, "workdir": str(run_test),
                "min_pareto_points": 1, "timeout_min": 30,
                "threads_per_worker": 2, "advanced_open": False}
    (copy / "study-ui-settings.json").write_text(json.dumps(settings, indent=2))
    logic.write_run_ui(run_test, {
        "args": ["--export", "--timeout", "1800"], "chain_active": True,
        "chain_index": 2, "mode": "export", "stage": "export", "pid": 999999,
        "command": ["optifem-run", "run_study.py", "--study", str(study_path),
                    "--workdir", str(run_test), "--export", "--timeout", "1800",
                    "--force"],
        "run_dir": str(run_test), "run_token": "20261116-214010-4bb5",
        "settings": dict(settings, dry_run=False), "study": str(study_path)})
    stale = {"command": ["optifem-run", "run_study.py", "--study",
                         str(root / "optifem-test" / "study.json"), "--workdir",
                         str(outside), "--report", "--force"],
             "mode": "report", "pid": 999998, "run_dir": str(outside),
             "run_token": "20261105-174822-1cb5",
             "settings": {"full_chain": True, "mode": "full", "samples": 24,
                          "workers": 4}}
    logic.write_run_ui(copy / "run", stale)
    logic.write_run_ui(outside, dict(stale, args=["--report"], chain_active=True,
                                     chain_index=3, stage="report"))
    return study_path, run_test, outside


# ------------------------------------------------------------ logic (host)
class TestResolveWorkdir(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t236-resolve-"))
        self.study = self.tmp / "study.json"
        self.study.write_text("{}")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def settings(self, **values):
        (self.tmp / "study-ui-settings.json").write_text(json.dumps(values))

    def test_default_is_study_folder_run(self):
        self.assertEqual(logic.resolve_workdir(self.study), self.tmp / "run")
        self.assertIsNone(logic.resolve_workdir(None))
        self.assertIn("default", logic.workdir_source(self.study))

    def test_settings_win_over_document_and_hint(self):
        self.settings(workdir=str(self.tmp / "run-test"))
        document = types.SimpleNamespace(OptiFEM_Workdir=str(self.tmp / "doc"))
        self.assertEqual(logic.resolve_workdir(self.study, document,
                                               hint=self.tmp / "hint"),
                         self.tmp / "run-test")
        self.assertEqual(logic.workdir_source(self.study, document),
                         "study-ui-settings.json")

    def test_document_then_hint_then_default(self):
        self.settings(workdir=None, samples=10)
        document = types.SimpleNamespace(OptiFEM_Workdir=str(self.tmp / "doc"))
        self.assertEqual(logic.resolve_workdir(self.study, document,
                                               hint=self.tmp / "hint"),
                         self.tmp / "doc")
        self.assertEqual(logic.resolve_workdir(self.study, hint=self.tmp / "hint"),
                         self.tmp / "hint")
        empty = types.SimpleNamespace(OptiFEM_Workdir="")
        self.assertEqual(logic.resolve_workdir(self.study, empty), self.tmp / "run")

    def test_relative_workdir_is_relative_to_the_study(self):
        self.settings(workdir="run-test")
        self.assertEqual(logic.resolve_workdir(self.study), self.tmp / "run-test")

    def test_operator_copy_resolves_run_test(self):
        study_path, run_test, _outside = operator_copy(self.tmp / "op")
        self.assertEqual(logic.resolve_workdir(study_path), run_test)
        # The old entry points handed <study>/run: it is only a hint now.
        self.assertEqual(logic.resolve_workdir(study_path,
                                               hint=study_path.parent / "run"),
                         run_test)


class TestContainment(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t236-inside-"))
        self.work = self.tmp / "run-test"
        (self.work / "pilot-1").mkdir(parents=True)
        (self.tmp / "run-test2").mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_inside_outside(self):
        self.assertTrue(logic.inside_workdir(self.work, self.work))
        self.assertTrue(logic.inside_workdir(self.work / "pilot-1", self.work))
        self.assertTrue(logic.inside_workdir(str(self.work) + "/", self.work))
        self.assertFalse(logic.inside_workdir(self.tmp / "run-test2", self.work))
        self.assertFalse(logic.inside_workdir(self.tmp, self.work))
        self.assertFalse(logic.inside_workdir(self.work / ".." / "x", self.work))
        self.assertFalse(logic.inside_workdir(None, self.work))
        self.assertFalse(logic.inside_workdir(self.work, None))

    def test_symlink_escape_is_outside(self):
        target = self.tmp / "elsewhere"
        target.mkdir()
        os.symlink(target, self.work / "link")
        self.assertFalse(logic.inside_workdir(self.work / "link", self.work))

    def test_short_texts(self):
        self.assertEqual(logic.short_path("/a/b/optifem-test/run"),
                         chr(0x2026) + "/optifem-test/run")
        self.assertEqual(logic.folder_name(self.work), "run-test")

    def test_refusal_line_names_the_folder(self):
        view = {"state": "refused", "reason": "report refused: stale mesh"}
        self.assertEqual(logic.status_line("report", view, 1.0, chain=True,
                                           folder="run-test"),
                         "full chain: report refused in run-test: stale mesh")
        self.assertEqual(logic.status_line("report", view, 1.0, chain=True),
                         "full chain: report refused: stale mesh")


# ------------------------------------------------------------ GUI model (Qt)
@unittest.skipUnless(_qt_available(), "PySide not available")
class WorkdirGuiCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t236-gui-"))
        self.study, self.run_test, self.outside = operator_copy(self.tmp)
        self.launches = []
        self.stops = []
        self.procs = []
        self.asked = []
        self.answer = None
        self.found = None
        self.widgets = []

    def tearDown(self):
        self.kill_all()
        for widget in self.widgets:
            try:
                widget.timer.stop()
                widget.watch_timer.stop()
                widget._settings_timer.stop()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def kill_all(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def sleeper(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                start_new_session=True)
        self.procs.append(proc)
        return proc

    def make(self, study_path=None, workdir=None, **extra):
        from OptiFEM.gui import run_widget

        def launcher(study_path, workdir, args, runner=None):
            proc = self.sleeper()
            self.launches.append((str(workdir), list(args)))
            return proc.pid, ["optifem-run", "run_study.py", "--study",
                              str(study_path), "--workdir", str(workdir)] + list(args)

        def stopper(directory, runner=None):
            self.stops.append(str(directory))
            return True, "stopped"

        def choice(stages, reason):
            self.asked.append((list(stages), reason))
            return self.answer

        widget = run_widget.Run.create(
            None, study_path, workdir,
            status_fn=lambda *a, **k: None, launcher=launcher, stopper=stopper,
            resume_choice=choice, study_finder=lambda: self.found,
            memory_info=lambda: {"total": 64 * 1024 ** 3,
                                 "available": 48 * 1024 ** 3},
            opener=lambda path: True, **extra)
        widget.watch_timer.stop()
        self.widgets.append(widget)
        return widget

    def assert_never_outside(self):
        for where, _args in self.launches:
            self.assertTrue(logic.inside_workdir(where, self.run_test),
                            "launched outside the working folder: %s" % where)
        self.assertEqual(logic.read_run_ui(self.outside)["run_token"],
                         "20261105-174822-1cb5", "outside record was rewritten")


class TestOperatorCaseEveryOpenPath(WorkdirGuiCase):
    def check_run_test(self, widget):
        self.assertEqual(widget.workdir, self.run_test)
        self.assertTrue(widget.run_dir is None
                        or logic.inside_workdir(widget.run_dir, self.run_test))
        self.assertEqual(widget.folder_full, str(self.run_test))
        record = widget.resume_plan()
        self.assertIsNotNone(record)
        self.assertEqual(record["stage"], "export")
        self.assertEqual(Path(record["run_dir"]), self.run_test)
        self.assertEqual(self.asked, [])

    def test_study_known_at_construction_with_the_old_default_hint(self):
        # Old docks/RunCommand handed <study>/run.
        widget = self.make(self.study, self.study.parent / "run")
        self.check_run_test(widget)
        widget.resume()
        self.assertEqual(self.launches[-1][0], str(self.run_test))
        self.assertIn("--export", self.launches[-1][1])
        # T-237: this fixture study cannot be plan-checked, so Resume keeps
        # the recorded export and says so (still in run-test).
        self.assertIn("in run-test", widget.status_label.text())
        self.assertIn("resuming export as recorded", widget.status_label.text())
        self.assert_never_outside()

    def test_study_found_later_by_the_watch_timer(self):
        widget = self.make()
        self.assertIsNone(widget.workdir)
        self.found = self.study
        self.assertTrue(widget.check_study_changes())
        self.check_run_test(widget)
        self.assert_never_outside()

    def test_after_a_new_study_style_reload_from_another_study(self):
        other = self.tmp / "other"
        other.mkdir()
        from tests.unit.test_run_tab import study as make_study, write_study
        other_study = write_study(other, make_study())
        widget = self.make(other_study, other / "custom-run")
        self.assertEqual(widget.workdir, other / "custom-run")
        self.found = self.study
        widget.check_study_changes()
        # Re-resolved for the new study: never kept from the other study.
        self.check_run_test(widget)
        self.assertNotEqual(widget.workdir, other / "custom-run")
        self.assert_never_outside()

    def test_start_without_a_known_workdir_uses_run_test(self):
        widget = self.make()
        self.assertIsNone(widget.workdir)
        self.found = self.study
        # Start adopts the study (its saved settings: Full chain) and runs
        # the first stage inside run-test, never <study>/run.
        widget.start()
        self.assertTrue(self.launches, widget.status_label.text())
        self.assertEqual(widget.workdir, self.run_test)
        self.assertTrue(logic.inside_workdir(self.launches[-1][0], self.run_test))
        self.assertIn("in run-test", widget.status_label.text())
        self.assert_never_outside()

    def test_settings_saved_before_adoption_keep_the_workdir(self):
        from OptiFEM.gui import run_widget
        widget = self.make()
        # Patch the module object the widget uses (other suites may reload
        # OptiFEM.gui.run_tab, so it can differ from this module's import).
        with mock.patch.object(run_widget.logic, "resolve_study_path",
                               return_value=self.study):
            widget.samples_spin.setValue(40)
            widget.flush_settings()
        saved = logic.load_ui_settings(self.study)
        self.assertEqual(saved["workdir"], str(self.run_test))
        self.assertEqual(saved["samples"], 40)

    def test_dock_entry_point_uses_the_resolver(self):
        fake_gui = types.ModuleType("FreeCADGui")
        fake_gui.getMainWindow = lambda: None
        fake_gui.activeDocument = lambda: None
        with mock.patch.dict(sys.modules, {"FreeCADGui": fake_gui}):
            sys.modules.pop("OptiFEM.ui.docks", None)
            try:
                from OptiFEM.ui import docks
            except Exception as exc:  # pragma: no cover - panels need Qt/FreeCAD
                self.skipTest("docks not importable here: %s" % exc)
            document = types.SimpleNamespace(
                FileName=str(self.study.parent / "test-1.FCStd"))
            study_path, workdir = docks._study_paths(document)
        sys.modules.pop("OptiFEM.ui.docks", None)
        self.assertEqual(Path(study_path), self.study)
        self.assertEqual(Path(workdir), self.run_test)


class TestContainmentGui(WorkdirGuiCase):
    def point_outside(self, **extra):
        payload = {"pid": 999997, "mode": "report", "stage": "report",
                   "args": ["--report"], "chain_active": True, "chain_index": 3,
                   "run_dir": str(self.outside)}
        payload.update(extra)
        logic.write_run_ui(self.run_test, payload)

    def test_outside_run_ui_is_ignored_with_one_line(self):
        self.point_outside()
        widget = self.make(self.study)
        self.assertIsNone(widget.run_meta)
        self.assertIsNone(widget.run_dir)
        self.answer = None
        self.assertIsNone(widget.resume())
        self.assertEqual(self.launches, [])
        text = widget.status_label.text()
        self.assertIn("Ignored an old run record pointing to "
                      + chr(0x2026) + "/optifem-test/run (outside the working folder).",
                      text)
        self.assertIn("Nothing to resume in run-test", text)
        self.assertEqual(len(self.asked), 1)
        self.assertIn("outside the working folder", widget.folder_label.toolTip())
        # Picking a stage stays scoped to the workdir.
        self.answer = "export"
        widget.resume()
        self.assertEqual(self.launches[-1][0], str(self.run_test))
        self.assert_never_outside()

    def test_outside_stop_record_is_ignored(self):
        logic.write_stop_record(self.run_test, {
            "stage": "report", "run_dir": str(self.outside),
            "workdir": str(self.outside), "args": ["--report"],
            "chain_active": True, "chain_index": 3})
        widget = self.make(self.study)
        record = widget.resume_plan()
        # Falls back to run-test/run_ui.json (export), never the outside dir.
        self.assertEqual(record["stage"], "export")
        self.assertEqual(Path(record["run_dir"]), self.run_test)
        self.assertIn("Ignored an old run record", widget.ignored_note)

    def test_pilot_dirs_inside_stay_valid(self):
        pilot = self.run_test / "pilot-20261116-214010-4bb5"
        pilot.mkdir()
        logic.write_run_ui(self.run_test, {
            "pid": 999996, "mode": "pilot", "stage": "pilot",
            "args": ["--campaign", "--samples", "1", "--workers", "1"],
            "run_dir": str(pilot), "run_token": "20261116-214010-4bb5",
            "chain_active": False})
        widget = self.make(self.study)
        self.assertEqual(widget.run_dir, pilot)
        widget.resume()
        self.assertEqual(self.launches[-1][0], str(pilot))
        self.assertIn("in run-test/pilot-20261116-214010-4bb5",
                      widget.status_label.text())

    def test_stop_and_live_pids_ignore_outside_dirs(self):
        proc = self.sleeper()
        self.point_outside(pid=proc.pid)
        widget = self.make(self.study)
        self.assertNotIn(proc.pid, widget._live_pids())
        widget.run_dir = self.outside
        self.assertEqual(widget._stop_dirs(), [self.run_test])
        self.assertEqual(widget._run_base(), self.run_test)
        widget.stop()
        self.assertEqual(self.stops, [str(self.run_test)])
        record = json.loads((self.run_test / "campaign" / "stopped.json").read_text())
        self.assertEqual(record["run_dir"], str(self.run_test))
        self.assertIsNone(proc.poll(), "an outside pid was touched")
        self.assert_never_outside()

    def test_resume_never_launches_outside(self):
        widget = self.make(self.study)
        record = {"stage": "report", "run_dir": str(self.outside),
                  "args": ["--report"]}
        with mock.patch.object(type(widget), "resume_plan", lambda _w: record):
            self.assertIsNone(widget.resume())
        self.assertEqual(self.launches, [])
        self.assertIn("Resume refused", widget.status_label.text())


class TestFolderRow(WorkdirGuiCase):
    def test_row_elides_and_tooltip_has_the_full_path(self):
        widget = self.make(self.study)
        widget.widget.resize(420, 900)
        widget.widget.show()
        self.app.processEvents()
        widget.folder_label.resize(90, widget.folder_label.height())
        widget._elide_folder()
        self.assertNotEqual(widget.folder_label.text(), str(self.run_test))
        self.assertTrue(widget.folder_label.text().startswith(chr(0x2026)))
        self.assertIn(str(self.run_test), widget.folder_label.toolTip())
        self.assertIn("study-ui-settings.json", widget.folder_label.toolTip())
        for button in (widget.browse_button, widget.open_folder_button):
            self.assertLessEqual(len(button.text().split()), 3)
        self.assertGreaterEqual(420, widget.widget.minimumSizeHint().width())
        widget.widget.hide()

    def test_browse_persists_and_rereads(self):
        other = self.tmp / "copy" / "run-b"
        (other / "campaign").mkdir(parents=True)
        logic.write_run_ui(other, {"pid": 999995, "mode": "optimize",
                                   "stage": "optimize", "run_dir": str(other),
                                   "args": ["--optimize"], "chain_active": False})
        chosen = []
        widget = self.make(self.study, folder_dialog=lambda current: (
            chosen.append(current) or str(other)))
        self.assertEqual(widget.browse_workdir(), other)
        self.assertEqual(chosen, [self.run_test])
        self.assertEqual(logic.load_ui_settings(self.study)["workdir"], str(other))
        self.assertEqual(widget.run_meta["stage"], "optimize")
        self.assertEqual(widget.folder_full, str(other))
        self.assertIn("run-b", widget.status_label.text())
        record = widget.resume_plan()
        self.assertEqual(record["stage"], "optimize")
        # A fresh widget (FreeCAD restart) opens on the browsed folder.
        again = self.make(self.study, self.study.parent / "run")
        self.assertEqual(again.workdir, other)

    def test_browse_is_disabled_while_a_run_is_active(self):
        widget = self.make(self.study)
        widget.chain_check.setChecked(False)
        widget.mode_buttons["export"].setChecked(True)
        widget.start()
        self.assertEqual(widget.state, "running")
        widget._update_open_buttons()
        self.assertFalse(widget.browse_button.isEnabled())
        self.assertFalse(widget.set_workdir(self.tmp / "elsewhere"))
        self.assertEqual(widget.workdir, self.run_test)
        self.assertEqual(logic.load_ui_settings(self.study)["workdir"],
                         str(self.run_test))


class TestRefusalNamesFolder(WorkdirGuiCase):
    def test_refused_report_names_the_folder(self):
        widget = self.make(self.study)
        widget.chain_check.setChecked(False)
        widget.mode_buttons["report"].setChecked(True)
        widget.start()
        self.kill_all()
        (self.run_test / "campaign" / "exit.json").write_text(json.dumps(
            {"state": "refused", "stage": "report", "code": "X002",
             "reason": "report refused: Results were computed with mesh 8 mm, "
                       "order 1; study now uses mesh 6 mm, order 2",
             "finished_epoch": time.time() + 1}))
        view = widget.poll()
        self.assertEqual(view["state"], "refused")
        self.assertIn("report refused in run-test: Results were computed",
                      widget.status_label.text())

    def test_chain_stop_text_names_the_folder(self):
        widget = self.make(self.study)
        widget.chain = list(widget.CHAIN_STAGES)
        widget.chain_index = widget.CHAIN_STAGES.index("report")
        widget._advance_chain({"state": "refused", "reason": "stale mesh",
                               "failure_code": "X002"})
        self.assertIn("chain stopped at report in run-test", widget.stage_label.text())


if __name__ == "__main__":
    unittest.main()
