"""T-225 (G-105, G-106, G-107) Run tab: Stop records what was stopped, Resume
continues exactly that stage in its own folder and then the rest of the chain,
a refused/failed stage is never shown as 'complete', and the per-sample
timeout setting reaches every stage.

GUI-model tests use a fake launcher (sleeping python processes) and fake
artefacts; nothing here launches FreeCAD or a solver.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import mesh_advisor, study_db  # noqa: E402
from OptiFEM.gui import run_tab as logic  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402


def _qt_available():
    for name in ("PySide6", "PySide2"):
        try:
            __import__(name)
            return True
        except Exception:
            continue
    return False


# ------------------------------------------------------------ logic (host)
class TestStageOutcome(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t225-outcome-"))
        self.workdir = self.tmp / "run"
        (self.workdir / "campaign").mkdir(parents=True)
        self.since = time.time() - 0.5

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def exit_record(self, **record):
        record.setdefault("finished_epoch", time.time())
        (self.workdir / "campaign" / "exit.json").write_text(json.dumps(record))

    def test_refusal_record_wins_over_old_results(self):
        # The operator case: old optimization/export results exist, the report
        # was refused for a stale mesh.
        (self.workdir / "optimization.json").write_text("{}")
        os.utime(self.workdir / "optimization.json",
                 (self.since - 3600, self.since - 3600))
        self.exit_record(state="refused", stage="report", code="X002",
                         reason="report refused: Results were computed with mesh "
                                "8 mm, order 1; study now uses mesh 3 mm, order 1")
        outcome = logic.stage_outcome("report", self.workdir, self.workdir,
                                      since=self.since)
        self.assertEqual(outcome["state"], "refused")
        self.assertEqual(outcome["code"], "X002")
        self.assertIn("computed with mesh 8 mm", outcome["reason"])

    def test_an_older_exit_record_is_ignored(self):
        self.exit_record(state="refused", stage="report", reason="old",
                         finished_epoch=self.since - 600)
        report = self.workdir / "export" / "report"
        report.mkdir(parents=True)
        (report / "report.html").write_text("<html/>")
        outcome = logic.stage_outcome("report", self.workdir, self.workdir,
                                      since=self.since)
        self.assertEqual(outcome["state"], "completed")

    def test_complete_needs_a_fresh_artefact(self):
        old = self.workdir / "optimization.json"
        old.write_text("{}")
        os.utime(old, (self.since - 3600, self.since - 3600))
        outcome = logic.stage_outcome("optimize", self.workdir, self.workdir,
                                      since=self.since)
        self.assertEqual(outcome["state"], "failed")
        self.assertEqual(outcome["code"], "X005")
        old.write_text("{}")
        self.assertEqual(logic.stage_outcome("optimize", self.workdir, self.workdir,
                                             since=self.since)["state"], "completed")

    def test_pilot_needs_done_rows(self):
        (self.workdir / "summary.json").write_text(json.dumps({"completed": 0}))
        self.assertEqual(logic.stage_outcome("pilot", self.workdir,
                                             since=self.since)["state"], "failed")
        store = study_db.RunStore(self.workdir / "study.db")
        store.enqueue({"x": 1.0})
        row = store.get(study_db.canonical_hash({"x": 1.0}))
        store.finish(row["run_id"], "done", None, None, 1.0)
        store.close()
        self.assertEqual(logic.stage_outcome("pilot", self.workdir,
                                             since=self.since)["state"], "completed")

    def test_stopped_pilot_with_pending_rows_is_not_complete(self):
        (self.workdir / "summary.json").write_text(json.dumps(
            {"completed": 1, "pending": 3, "stopped": True}))
        self.assertIsNone(logic.stage_artifact("pilot", self.workdir,
                                               since=self.since))
        self.exit_record(state="stopped", stage="campaign",
                         reason="stopped by user; 1 done, 3 pending (resumable)")
        outcome = logic.stage_outcome("pilot", self.workdir, since=self.since)
        self.assertEqual(outcome["state"], "stopped")

    def test_reason_comes_from_the_new_part_of_run_log(self):
        log = self.workdir / "run.log"
        log.write_text("run_study: report refused: an old refusal\n")
        offset = logic.log_size(self.workdir)
        with open(log, "a") as handle:
            handle.write("freecad: /x/FreeCADCmd\n"
                         "run_study: export: timeout per sample 60 s (source: cli)\n"
                         "run_study: export failed: no optimization.json\n")
        outcome = logic.stage_outcome("export", self.workdir, self.workdir,
                                      since=self.since, log_offset=offset)
        self.assertEqual(outcome["state"], "failed")
        self.assertEqual(outcome["reason"], "export failed: no optimization.json")

    def test_status_line_and_chain_verdict_never_say_complete(self):
        view = {"state": "refused", "reason": "report refused: stale mesh",
                "done": 5, "total": 5, "failed": 0}
        line = logic.status_line("report", view, 1.0, chain=True)
        self.assertEqual(line, "full chain: report refused: stale mesh")
        self.assertNotIn("complete", line)
        keep, verdict = logic.chain_verdict(view)
        self.assertFalse(keep)
        self.assertEqual(verdict, "refused: report refused: stale mesh")
        title, _hint = logic.failure_text("X002")
        self.assertIn("Refused", title)
        for code in ("X001", "X003", "X004", "X005"):
            self.assertNotIn("Unexpected", logic.failure_text(code)[0])

    def test_status_view_carries_the_refusal(self):
        view = logic.status_view({"state": "failed", "exit_state": "refused",
                                  "reason": "cannot start: memory", "code": "X001",
                                  "alive": False})
        self.assertEqual(view["state"], "refused")
        self.assertEqual(view["code"], "X001")
        self.assertIn("refused: cannot start: memory", view["text"])


class TestZombieIsNotAlive(unittest.TestCase):
    def test_exited_launcher_child_is_dead(self):
        """Smoke finding: the launcher's exited child stayed a zombie, so the
        Run tab waited for it forever after Stop and refused Resume."""
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        pid = proc.pid
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                state = Path("/proc/%d/stat" % pid).read_text().rsplit(")", 1)[1].split()[0]
            except OSError:
                break
            if state == "Z":
                break
            time.sleep(0.05)
        self.assertFalse(logic.pid_alive(pid))
        self.assertTrue(logic.pid_alive(os.getpid()))
        proc.wait(timeout=5)


class TestTimeoutLogic(unittest.TestCase):
    def test_default_from_the_study(self):
        self.assertEqual(logic.default_timeout_min({"solver": {"timeout_s": 600}}), 10)
        self.assertEqual(logic.default_timeout_min({"solver": {}}), 30)
        self.assertEqual(logic.default_timeout_min({}), 30)
        self.assertEqual(logic.default_timeout_min({"solver": {"timeout_s": 10 ** 7}}),
                         600)

    def test_with_timeout_replaces(self):
        self.assertEqual(logic.with_timeout(["--export", "--timeout", "5"], 120),
                         ["--export", "--timeout", "120"])

    def test_args_from_command(self):
        command = ["/x/optifem-run", "run_study.py", "--study", "/s/study.json",
                   "--workdir", "/w", "--optimize", "--optimize-samples", "6",
                   "--timeout", "600", "--force"]
        args = logic.args_from_command(command)
        self.assertEqual(args, ["--optimize", "--optimize-samples", "6",
                                "--timeout", "600"])
        self.assertEqual(logic.stage_of_args(args), "optimize")
        self.assertEqual(logic.stage_of_args(["--report", "--resume"]), "report")

    def test_settings_whitelist_keeps_the_timeout(self):
        tmp = Path(tempfile.mkdtemp(prefix="t225-settings-"))
        try:
            study = tmp / "study.json"
            study.write_text("{}")
            logic.save_ui_settings(study, {"timeout_min": 12, "samples": 4})
            self.assertEqual(logic.load_ui_settings(study)["timeout_min"], 12)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_timeout_hint(self):
        est = {"time_per_run_s": 14 * 60}
        self.assertEqual(mesh_advisor.timeout_hint(10 * 60, est),
                         "timeout 10 min is shorter than the estimated ~14 min per "
                         "run; samples will be killed (S002)")
        self.assertEqual(mesh_advisor.timeout_hint(30 * 60, est), "")
        self.assertEqual(mesh_advisor.timeout_hint(60, None), "")


# ------------------------------------------------------------ GUI model (Qt)
class GuiCase(FakeMeminfoMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        from tests.unit.test_run_tab import study as make_study, write_study
        from OptiFEM.gui import run_widget
        self.tmp = Path(tempfile.mkdtemp(prefix="t225-gui-"))
        payload = make_study()
        payload["solver"] = {"timeout_s": 900}
        self.path = write_study(self.tmp, payload)
        self.workdir = self.tmp / "run"
        self.workdir.mkdir()
        self.launches = []
        self.stops = []
        self.procs = []
        self.asked = []

        def launcher(study_path, workdir, args, runner=None):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                    start_new_session=True)
            self.procs.append(proc)
            self.launches.append((str(workdir), list(args)))
            return proc.pid, ["optifem-run", "run_study.py", "--study", str(study_path),
                              "--workdir", str(workdir)] + list(args)

        def stopper(directory, runner=None):
            self.stops.append(str(directory))
            self.kill_all()
            return True, "stopped campaign; killed pids []; remaining none"

        def choice(stages, reason):
            self.asked.append((list(stages), reason))
            return self.answer

        self.answer = None
        self.widget = run_widget.Run.create(
            None, self.path, self.workdir,
            status_fn=lambda *a, **k: {"state": "running", "phase": "preflight",
                                       "done": 0, "total": 1, "alive": True},
            launcher=launcher, stopper=stopper, resume_choice=choice,
            memory_info=lambda: {"total": 64 * 1024 ** 3, "available": 48 * 1024 ** 3},
            opener=lambda path: True)
        self.widget.watch_timer.stop()

    def tearDown(self):
        self.kill_all()
        try:
            self.widget.timer.stop()
            self.widget.watch_timer.stop()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def kill_all(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    # fake stage results ------------------------------------------------
    def finish_pilot(self, run_dir, rows=1):
        run_dir = Path(run_dir)
        store = study_db.RunStore(run_dir / "study.db")
        for index in range(rows):
            values = {"Length": 10.0 + index}
            store.enqueue(values)
            row = store.get(study_db.canonical_hash(values))
            result = run_dir / "variants" / row["param_hash"][:16] / "run" / "result.json"
            result.parent.mkdir(parents=True)
            result.write_text(json.dumps({"status": "ok", "wall_s": 1.0}))
            store.finish(row["run_id"], "done", None, str(result), 1.0)
        store.close()
        (run_dir / "summary.json").write_text(json.dumps(
            {"completed": rows, "samples": rows, "wall_time": 1.0}))

    def finish_optimize(self):
        (self.workdir / "optimization.json").write_text(json.dumps(
            {"status": "passed", "selection_mode": "direct"}))

    def finish_export(self):
        (self.workdir / "export").mkdir(exist_ok=True)
        (self.workdir / "export" / "export_manifest.json").write_text("{}")

    def finish_report(self):
        (self.workdir / "export" / "report").mkdir(parents=True, exist_ok=True)
        (self.workdir / "export" / "report" / "report.html").write_text("<html/>")

    def stop_record(self):
        path = self.workdir / "campaign" / "stopped.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def start_chain_to_optimize(self):
        widget = self.widget
        widget.chain_check.setChecked(True)
        widget.start()
        self.assertEqual(widget.chain_stage, "pilot")
        pilot_dir = Path(widget.run_dir)
        self.kill_all()
        self.finish_pilot(pilot_dir)
        widget.poll()
        self.assertEqual(len(self.launches), 2, self.widget.stage_label.text())
        self.assertEqual(widget.chain_stage, "optimize")
        return pilot_dir


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestResumeChain(GuiCase):
    def test_stop_during_optimize_resumes_optimize_then_export_and_report(self):
        widget = self.widget
        self.start_chain_to_optimize()
        self.assertEqual(self.launches[1][0], str(self.workdir))
        widget.stop()
        record = self.stop_record()
        self.assertEqual(record["stage"], "optimize")
        self.assertEqual(record["run_dir"], str(self.workdir))
        self.assertTrue(record["chain_active"])
        self.assertIn("--optimize", record["args"])
        self.assertNotIn("--force", record["args"])
        self.assertEqual([item[0] for item in record["chain_results"]], ["pilot"])
        meta = logic.read_run_ui(self.workdir)
        self.assertEqual(meta["stopped"]["stage"], "optimize")

        widget.resume()
        self.assertEqual(len(self.launches), 3)
        where, args = self.launches[2]
        self.assertEqual(where, str(self.workdir))
        self.assertIn("--optimize", args)
        self.assertNotIn("--report", args)
        self.assertEqual(args, record["args"] + ["--resume"])
        self.assertEqual(widget.chain_stage, "optimize")
        self.assertEqual(self.asked, [], "a stop record never asks")

        self.kill_all()
        self.finish_optimize()
        widget.poll()
        self.assertEqual(len(self.launches), 4)
        self.assertIn("--export", self.launches[3][1])
        self.kill_all()
        self.finish_export()
        widget.poll()
        self.assertEqual(len(self.launches), 5)
        self.assertIn("--report", self.launches[4][1])
        self.kill_all()
        self.finish_report()
        widget.poll()
        self.assertEqual(len(self.launches), 5)
        self.assertIn("chain complete", widget.stage_label.text())
        self.assertEqual([item[0] for item in widget.chain_results],
                         ["pilot", "optimize", "export", "report"])
        self.assertIsNone(self.stop_record(), "spent stop record is retired")
        self.assertTrue(list((self.workdir / "campaign").glob("stopped-*.done.json")))

    def test_stop_during_pilot_resumes_in_the_same_pilot_folder(self):
        widget = self.widget
        widget.chain_check.setChecked(False)
        widget.mode_buttons["pilot"].setChecked(True)
        widget.start()
        pilot_dir = Path(widget.run_dir)
        self.assertTrue(pilot_dir.name.startswith("pilot-"))
        widget.stop()
        self.assertEqual(self.stop_record()["run_dir"], str(pilot_dir))
        # Simulate a FreeCAD restart: a fresh widget reads the stop record.
        widget.run_dir = None
        widget.run_token = None
        widget.resume()
        where, args = self.launches[-1]
        self.assertEqual(where, str(pilot_dir))
        self.assertEqual(args[-1], "--resume")
        self.assertEqual(Path(widget.run_dir), pilot_dir)
        self.assertEqual(widget.run_token, pilot_dir.name[len("pilot-"):])
        self.assertIsNone(widget.chain)
        self.kill_all()
        self.finish_pilot(pilot_dir)
        view = widget.poll()
        self.assertEqual(view["state"], "completed")
        self.assertIn("pilot complete", widget.status_label.text())

    def test_chain_pilot_stop_resume_continues_to_optimize(self):
        widget = self.widget
        widget.chain_check.setChecked(True)
        widget.start()
        pilot_dir = Path(widget.run_dir)
        widget.stop()
        widget.resume()
        self.assertEqual(self.launches[-1][0], str(pilot_dir))
        self.kill_all()
        self.finish_pilot(pilot_dir)
        widget.poll()
        self.assertEqual(len(self.launches), 3)
        self.assertEqual(self.launches[-1][0], str(self.workdir))
        self.assertIn("--optimize", self.launches[-1][1])

    def test_no_stop_record_asks_instead_of_report(self):
        widget = self.widget
        # The operator's run_ui.json: mode 'full', command '--report --resume'.
        logic.write_run_ui(self.workdir, {
            "pid": 999999, "mode": "full",
            "command": ["optifem-run", "run_study.py", "--study", str(self.path),
                        "--workdir", str(self.workdir), "--report", "--resume"],
            "settings": {"mode": "full", "full_chain": True, "samples": 24,
                         "workers": 3}})
        widget.chain_check.setChecked(True)
        self.answer = None
        self.assertIsNone(widget.resume())
        self.assertEqual(self.launches, [])
        self.assertEqual(len(self.asked), 1)
        self.assertIn("--report", self.asked[0][1])
        self.assertIn("Resume cancelled", widget.status_label.text())
        self.answer = "optimize"
        widget.resume()
        self.assertEqual(len(self.launches), 1)
        where, args = self.launches[0]
        self.assertEqual(where, str(self.workdir))
        self.assertIn("--optimize", args)
        self.assertNotIn("--report", args)
        self.assertEqual(args[-1], "--resume")
        self.assertEqual(widget.chain_stage, "optimize")

    def test_no_record_at_all_asks(self):
        self.answer = None
        self.assertIsNone(self.widget.resume())
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.launches, [])

    def test_resume_refuses_while_a_run_is_alive(self):
        self.start_chain_to_optimize()
        self.assertIsNone(self.widget.resume())
        self.assertEqual(len(self.launches), 2)
        self.assertIn("still active", self.widget.status_label.text())


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestHonestStatus(GuiCase):
    def refuse(self, directory, stage, reason, code):
        (Path(directory) / "campaign").mkdir(parents=True, exist_ok=True)
        (Path(directory) / "campaign" / "exit.json").write_text(json.dumps(
            {"state": "refused", "stage": stage, "reason": reason, "code": code,
             "finished_epoch": time.time()}))

    def test_refused_report_in_a_chain_stops_and_is_never_complete(self):
        widget = self.widget
        self.start_chain_to_optimize()
        self.kill_all()
        self.finish_optimize()
        widget.poll()
        self.kill_all()
        self.finish_export()
        widget.poll()
        self.assertEqual(widget.chain_stage, "report")
        self.kill_all()
        reason = ("report refused: Results were computed with mesh 8 mm, order 1; "
                  "study now uses mesh 3 mm, order 1")
        self.refuse(self.workdir, "report", reason, "X002")
        view = widget.poll()
        self.assertEqual(view["state"], "refused")
        self.assertIsNone(widget.chain)
        self.assertEqual(len(self.launches), 4)
        self.assertNotIn("complete", widget.status_label.text())
        self.assertIn("refused", widget.status_label.text())
        self.assertIn("computed with mesh 8 mm", widget.status_label.text())
        self.assertIn("chain stopped at report", widget.stage_label.text())
        self.assertIn("computed with mesh 8 mm", widget.failure_label.text())
        self.assertFalse(widget.completed)

    def test_single_stage_without_artefact_is_failed(self):
        widget = self.widget
        widget.chain_check.setChecked(False)
        widget.mode_buttons["export"].setChecked(True)
        widget.start()
        with open(self.workdir / "run.log", "a") as handle:
            handle.write("run_study: export failed: no optimization.json in %s\n"
                         % self.workdir)
        # Results of an earlier run are on disk but older than this stage.
        self.finish_pilot(self.workdir)
        for name in ("summary.json",):
            os.utime(self.workdir / name, (time.time() - 3600,) * 2)
        self.kill_all()
        view = widget.poll()
        self.assertEqual(view["state"], "failed")
        self.assertIn("export failed in run: no optimization.json", widget.status_label.text())
        self.assertNotIn("complete", widget.status_label.text())

    def test_refused_pilot_shows_refused(self):
        widget = self.widget
        widget.chain_check.setChecked(False)
        widget.mode_buttons["pilot"].setChecked(True)
        widget.start()
        self.refuse(widget.run_dir, "campaign", "cannot start: memory: mesh 1 mm "
                    "needs ~40 GB for one run", "X001")
        self.kill_all()
        view = widget.poll()
        self.assertEqual(view["state"], "refused")
        self.assertIn("pilot refused in run: cannot start: memory", widget.status_label.text())
        self.assertIn("Refused: not enough memory", widget.failure_label.text())


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestTimeoutSetting(GuiCase):
    def test_default_from_study_and_persisted(self):
        widget = self.widget
        self.assertEqual(widget.timeout_spin.value(), 15)  # 900 s / 60
        widget.timeout_spin.setValue(7)
        widget.flush_settings()
        saved = logic.load_ui_settings(self.path)
        self.assertEqual(saved["timeout_min"], 7)
        from OptiFEM.gui import run_widget
        again = run_widget.Run.create(None, self.path, self.workdir,
                                      status_fn=lambda *a, **k: None,
                                      launcher=lambda *a, **k: (1, ["x"]))
        again.watch_timer.stop()
        again.timer.stop()
        self.assertEqual(again.timeout_spin.value(), 7)

    def test_every_stage_gets_the_timeout(self):
        widget = self.widget
        widget.timeout_spin.setValue(3)
        settings = widget.settings()
        for stage in logic.MODES:
            args = widget._stage_args(stage, dict(settings, mode=stage))
            self.assertEqual(args[-2:], ["--timeout", "180"], stage)
            self.assertEqual(args.count("--timeout"), 1)
        with self.assertRaises(ValueError):
            widget._args(dict(settings, mode="full"))

    def test_chain_launches_carry_the_timeout(self):
        self.widget.timeout_spin.setValue(4)
        self.start_chain_to_optimize()
        for _where, args in self.launches:
            self.assertIn("--timeout", args)
            self.assertEqual(args[args.index("--timeout") + 1], "240")

    def test_hint_when_shorter_than_the_estimate(self):
        widget = self.widget
        widget.mesh_advice = {"estimate": {"time_per_run_s": 14 * 60}}
        widget.timeout_spin.setValue(10)
        # T-234: one short visible sentence; the full hint in the tooltip.
        self.assertIn("~14 min", widget.timeout_hint_label.text())
        self.assertTrue(widget.timeout_hint_label.isVisibleTo(widget.widget))
        self.assertIn("timeout 10 min is shorter than the estimated ~14 min",
                      widget.timeout_hint_label.toolTip())
        widget.timeout_spin.setValue(20)
        self.assertEqual(widget.timeout_hint_label.text(), "")
        self.assertFalse(widget.timeout_hint_label.isVisibleTo(widget.widget))


if __name__ == "__main__":
    unittest.main(verbosity=2)
