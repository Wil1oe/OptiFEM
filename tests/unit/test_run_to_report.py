"""T-252 (F-10): the 'Run study to report' toolbar/menu command.

Host part: the command spec, icon, tooltip and its registration in
InitGui (fake FreeCADGui). Qt part (offscreen, fake launcher, fake memory
reading and fake phase plan; nothing solves): the confirmation dialog's
plan/cost summary, the refusal paths with the existing actionable lines,
Cancel leaving the Run tab as it was, and Start launching the full chain.
"""

import ast
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.commands import run_to_report  # noqa: E402
from tests.unit.test_chain_advance import ChainCase, _qt_available  # noqa: E402

ICONS = ROOT / "Mod" / "OptiFEM" / "resources" / "icons"
GiB = 1024 ** 3
FAKE_PHASES = ([{"id": "doe", "phase": "doe", "total": 24, "workers": 2, "scale": 1.0},
                {"id": "verify", "phase": "verify", "total": 1, "workers": 1,
                 "scale": 2.0}], {"time_per_run_s": 30.0, "source": "mesh estimate (test)"})


class TestCommandSpec(unittest.TestCase):
    def test_spec_icon_and_tooltip(self):
        spec = run_to_report.SPEC
        self.assertEqual(spec.name, "OptiFEM_RunToReport")
        self.assertEqual(spec.menu_text, "Run study to report")
        self.assertTrue((ICONS / spec.icon).is_file())
        self.assertIn("<svg", (ICONS / spec.icon).read_text())
        for word in ("Full chain", "pilot", "optimize", "export", "report",
                     "memory guard", "confirm"):
            self.assertIn(word, spec.tooltip)

    def test_resources_and_activation_with_a_fake_controller(self):
        calls = []

        class Controller:
            def run_study_to_report(self):
                calls.append("run")
                return {"started": True}
        command = run_to_report.RunToReportCommand(str(ICONS), controller=Controller)
        resources = command.GetResources()
        self.assertEqual(Path(resources["Pixmap"]).name, "run_to_report.svg")
        self.assertEqual(resources["MenuText"], "Run study to report")
        self.assertTrue(command.IsActive())
        self.assertEqual(command.Activated(), {"started": True})
        self.assertEqual(calls, ["run"])
        missing = run_to_report.RunToReportCommand(str(ICONS), controller=lambda: None)
        self.assertFalse(missing.Activated()["started"])

    def test_register_adds_the_freecad_command(self):
        added = {}
        fake = types.ModuleType("FreeCADGui")
        fake.addCommand = lambda name, command: added.setdefault(name, command)
        with mock.patch.dict(sys.modules, {"FreeCADGui": fake}):
            self.assertEqual(run_to_report.register(str(ICONS)), ["OptiFEM_RunToReport"])
        self.assertIsInstance(added["OptiFEM_RunToReport"],
                              run_to_report.RunToReportCommand)

    def test_initgui_registers_it_after_the_run_button(self):
        source = (ROOT / "Mod" / "OptiFEM" / "InitGui.py").read_text()
        self.assertIn("run_to_report.RunToReportCommand(ICON_DIR)", source)
        self.assertIn("command_names.insert(at, run_to_report.SPEC.name)", source)
        tree = ast.parse(source)
        self.assertTrue(any(isinstance(node, ast.ClassDef)
                            and node.name == "OptiFEMWorkbench" for node in tree.body))


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestRunToReportWidget(ChainCase):
    def setUp(self):
        # Own settings file: the SSH test must not leave 'Offload to: SSH'
        # in the suite's shared isolated settings.
        import shutil
        import tempfile
        self.settings_dir = Path(tempfile.mkdtemp(prefix="t252-rtr-"))
        self.addCleanup(shutil.rmtree, str(self.settings_dir), True)
        self.env = mock.patch.dict("os.environ", {
            "OPTIFEM_SETTINGS_FILE": str(self.settings_dir / "settings.json")})
        self.env.start()
        self.addCleanup(self.env.stop)
        super().setUp()
        widget = self.widget
        widget.phase_plan = lambda study, workdir, settings: FAKE_PHASES
        widget.chain_check.setChecked(False)
        widget.mode_buttons["pilot"].setChecked(True)
        widget.samples_spin.setValue(24)
        self.summaries = []
        self.answer = True

        def confirm(summary):
            self.summaries.append(summary)
            return self.answer
        widget.report_confirm = confirm

    def rows(self):
        return dict(self.summaries[-1]["rows"])

    def test_confirm_shows_the_plan_and_starts_the_full_chain(self):
        widget = self.widget
        result = widget.run_study_to_report()
        self.assertTrue(result["started"], result)
        rows = self.rows()
        self.assertEqual(rows["Stages"], "pilot → optimize → export → report")
        self.assertEqual(rows["Mesh"], "2 mm, order 1")
        self.assertTrue(rows["Samples"].startswith("24 "))
        self.assertTrue(rows["Workers"].startswith("2 × 1 thread"))
        self.assertTrue(rows["Memory guard"])
        self.assertNotIn("refuses", rows["Memory guard"])
        self.assertEqual(rows["Runs on"], "this computer")
        # 30 s mesh estimate, no pilot: 30 + 24*30/2 + 1*30*2 + 60 + 180 = 690 s
        self.assertTrue(rows["Estimated time"].startswith("0:11:30 (mesh estimate (test))"),
                        rows["Estimated time"])
        self.assertIn("Working folder", rows)
        self.assertTrue(widget.chain_check.isChecked())
        self.assertEqual(len(self.launches), 1)
        self.assertIn("--samples", self.launches[0][1])  # the pilot of the chain
        self.assertEqual(widget.chain_stage, "pilot")
        self.assertEqual(widget.overall_plan["stages"],
                         ["pilot", "optimize", "export", "report"])

    def test_cancel_changes_nothing(self):
        widget = self.widget
        self.answer = False
        study_before = Path(self.path).read_text()
        result = widget.run_study_to_report()
        self.assertTrue(result["cancelled"])
        self.assertFalse(result["started"])
        self.assertEqual(self.launches, [])
        self.assertFalse(widget.chain_check.isChecked(), "Cancel restores the mode")
        self.assertEqual(Path(self.path).read_text(), study_before,
                         "the study is never changed")
        self.assertEqual(widget.status_label.text(), "Run study to report cancelled")

    def test_refuses_with_the_preflight_lines(self):
        from tests.unit.test_run_tab import study as make_study, write_study
        payload = make_study()
        payload["parameters"] = []
        write_study(self.tmp, payload)
        widget = self.widget
        widget.refresh_from_disk(force=True)
        result = widget.run_study_to_report()
        self.assertFalse(result["started"])
        self.assertIn("No sampled parameters - Add at least one continuous parameter.",
                      result["refused"])
        self.assertEqual(self.summaries, [], "no dialog for a study that is not ready")
        self.assertEqual(self.launches, [])
        self.assertTrue(widget.status_label.text().startswith(
            "Run study to report refused: "))

    def test_refuses_while_a_run_is_active(self):
        widget = self.widget
        widget.start()
        count = len(self.launches)
        result = widget.run_study_to_report()
        self.assertFalse(result["started"])
        self.assertTrue(result["refused"][0].startswith("A run is already active"))
        self.assertEqual(len(self.launches), count)

    def test_refuses_with_dry_run_on(self):
        self.widget.dry_check.setChecked(True)
        result = self.widget.run_study_to_report()
        self.assertIn("Dry run is on", result["refused"][-1])
        self.assertEqual(self.launches, [])

    def test_memory_guard_refusal_is_never_bypassed(self):
        widget = self.widget
        refuse = {"refuse": True, "message": "needs ~40 GiB, 2 GiB free"}
        with mock.patch.object(type(widget), "memory_plan", return_value=refuse):
            result = widget.run_study_to_report()
        self.assertFalse(result["started"])
        self.assertIn("memory", result["refused"][0])
        self.assertEqual(self.summaries, [], "no Start button for a refused plan")
        self.assertEqual(self.launches, [])
        self.assertFalse(widget.chain_check.isChecked())

    def test_ssh_target_names_the_host_and_the_remote_guard(self):
        widget = self.widget
        widget.offload_host_edit.setText("user@remote")
        widget.offload_dir_edit.setText("/data/optifem")
        widget.set_offload_target("ssh")
        self.answer = False
        widget.run_study_to_report()
        rows = self.rows()
        self.assertEqual(rows["Runs on"], "SSH host user@remote:/data/optifem")
        self.assertIn("checked on user@remote", rows["Memory guard"])
        self.assertIn("upload/setup", rows["Stages"])
        self.assertIn("fetch/import", rows["Stages"])

    def test_summary_text_is_one_line_per_row(self):
        summary = self.widget.run_plan_summary()
        text = self.widget.summary_text(summary)
        self.assertEqual(len(text.splitlines()), len(summary["rows"]))
        self.assertTrue(text.splitlines()[0].startswith("Stages: "))
        json.dumps(summary["rows"])  # plain data for the log


if __name__ == "__main__":
    unittest.main(verbosity=2)
