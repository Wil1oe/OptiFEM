"""T-228 (G-109): the Run-tab full chain advances after every stage.

Since T-226, --status returns state 'done' once a stage process has exited;
poll() only built the final view for non-'done' states, so the chain stopped
after the pilot. These tests drive the chain with a fake launcher (sleeping
python processes) and a status function that returns the CAPTURED REAL
payloads in tests/fixtures/run_tab_payloads/ (see tests/run_tab_payloads.py),
including 'done' with the process gone and the T-226 progress block.
Nothing here launches FreeCAD or a solver.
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
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.cli import run_study  # noqa: E402
from OptiFEM.gui import run_tab as logic  # noqa: E402
from tests import run_tab_payloads as payloads  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402

GiB = 1024 ** 3
RUNNING = {"pilot": "smoke_pilot_running", "optimize": "smoke_optimize_doe_running",
           "export": "smoke_export_running", "report": "smoke_report_running"}
DONE = {"pilot": "operator_pilot_done", "optimize": "smoke_optimize_done",
        "export": "smoke_export_done", "report": "smoke_report_done"}


def _qt_available():
    for name in ("PySide6", "PySide2"):
        try:
            __import__(name)
            return True
        except Exception:
            continue
    return False


# ------------------------------------------------------------ logic (host)
class TestTerminalStates(unittest.TestCase):
    def test_every_cli_state_but_running_is_terminal(self):
        self.assertIn("done", run_study.STATUS_STATES)
        for state in run_study.STATUS_STATES:
            self.assertEqual(logic.is_terminal(state), state != "running", state)
        for state in ("completed", "refused"):
            self.assertTrue(logic.is_terminal(state))
        self.assertFalse(logic.is_terminal(None))
        self.assertFalse(logic.is_terminal("unknown"))

    def test_operator_payload_is_a_finished_stage(self):
        payload = payloads.load("operator_pilot_done", run_dir="/w/pilot-x",
                                workdir="/w")
        self.assertEqual(payload["state"], "done")
        self.assertFalse(payload["alive"])
        self.assertEqual(payload["progress"]["state"], "finished")
        view = logic.status_view(payload, "/w")
        self.assertEqual(view["state"], "done")
        self.assertTrue(logic.stage_finished(view["state"], False, payload))
        self.assertFalse(logic.stage_finished(view["state"], True, payload))

    def test_finished_without_payload_or_with_a_dead_running_pid(self):
        self.assertTrue(logic.stage_finished("unknown", False, None))
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=10)
        stale = payloads.load("smoke_pilot_running", pid=dead.pid)
        self.assertTrue(logic.stage_finished("running", False, stale))
        live = payloads.load("smoke_pilot_running", pid=os.getpid())
        self.assertFalse(logic.stage_finished("running", False, live),
                         "a payload whose own stage pid is alive keeps it live")

    def test_fixtures_are_real_shaped_and_path_free(self):
        names = payloads.names()
        for name in list(RUNNING.values()) + list(DONE.values()) + [
                "operator_pilot_stopped", "operator_pilot_summary",
                "operator_pilot_progress", "operator_pilot_result",
                "smoke_pilot_done", "smoke_optimize_verify_running"]:
            self.assertIn(name, names)
        for name in names:
            text = (payloads.FIXTURES / ("%s.json" % name)).read_text()
            self.assertNotIn("/home/", text, name)
            self.assertTrue(payloads.raw(name)["source"], name)
        optimize = payloads.load("smoke_optimize_done", run_dir="/w")
        self.assertEqual(optimize["state"], "done")
        self.assertEqual([row["phase"] for row in optimize["progress"]["phases"]],
                         ["doe", "verify"])
        self.assertEqual(payloads.load("smoke_pilot_running", run_dir="/r")["workdir"],
                         "/r")
        for name in ("smoke_export_done", "smoke_report_done"):
            # Real: --status of an export/report store after exit has no
            # manifest, so status_workdir returns None.
            self.assertIsNone(payloads.load(name))


# ------------------------------------------------------------ GUI model (Qt)
class ChainCase(FakeMeminfoMixin, unittest.TestCase):
    MIN_SUCCESS = None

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
        self.tmp = Path(tempfile.mkdtemp(prefix="t228-chain-"))
        # T-253: finished export/report record their wall time; keep it here.
        from unittest import mock
        times_env = mock.patch.dict(os.environ, {
            "OPTIFEM_STAGE_TIMES_FILE": str(self.tmp / "stage_times.json")})
        times_env.start()
        self.addCleanup(times_env.stop)
        study = make_study()
        if self.MIN_SUCCESS is not None:
            study.setdefault("optimization", {})["min_success_fraction"] = self.MIN_SUCCESS
        self.path = write_study(self.tmp, study)
        self.workdir = self.tmp / "run"
        self.workdir.mkdir()
        self.launches = []
        self.procs = []
        self.served = []
        self.memory = {"total": 64 * GiB, "available": 48 * GiB}
        self.fail_launch = None
        self.overrides = {}

        def launcher(study_path, run_dir, args, runner=None):
            stage = logic.stage_of_args(args)
            if self.fail_launch and self.fail_launch == stage:
                raise OSError("launcher not found: /nowhere/optifem-run")
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                    start_new_session=True)
            self.procs.append(proc)
            self.launches.append((str(run_dir), list(args)))
            return proc.pid, ["optifem-run", "run_study.py", "--study", str(study_path),
                              "--workdir", str(run_dir)] + list(args)

        def stopper(directory, runner=None):
            self.kill_all()
            return True, "stopped campaign; killed pids []; remaining none"

        self.widget = run_widget.Run.create(
            None, self.path, self.workdir, status_fn=self.status, launcher=launcher,
            stopper=stopper, resume_choice=lambda stages, reason: None,
            memory_info=lambda: dict(self.memory), opener=lambda path: True)
        self.widget.watch_timer.stop()
        widget = self.widget
        widget.chain_check.setChecked(True)  # Run full raises samples to >= 24
        widget.samples_spin.setValue(6)
        widget.workers_spin.setValue(2)
        widget.threads_spin.setValue(1)
        widget.timeout_spin.setValue(7)

    def tearDown(self):
        self.kill_all()
        try:
            self.widget.timer.stop()
            self.widget.watch_timer.stop()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    # -------------------------------------------------------- helpers
    def kill_all(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def stage(self):
        widget = getattr(self, "widget", None)  # attach() polls in __init__
        return (widget.chain_stage or widget.active_stage) if widget else None

    def status(self, run_dir, runner=None):
        """The captured real payload for the current stage: the running one
        while the fake process lives, the finished one once it is gone."""
        stage = self.stage()
        if stage is None:
            return None
        proc = self.procs[-1] if self.procs else None
        alive = proc is not None and proc.poll() is None
        name = (RUNNING if alive else DONE)[stage]
        payload = payloads.load(name, run_dir=run_dir, workdir=self.workdir,
                                study_dir=self.tmp)
        if payload is not None:
            payload["pid"] = proc.pid if proc is not None else None
            payload.update(self.overrides.get((stage, alive), {}))
        self.served.append((stage, name, (payload or {}).get("state")))
        return payload

    def finish_pilot(self, run_dir, failed=0):
        run_dir = Path(run_dir)
        payloads.write("operator_pilot_summary", run_dir / "summary.json",
                       run_dir=run_dir, workdir=self.workdir, study_dir=self.tmp)
        payloads.write("operator_pilot_progress", run_dir / "campaign" / "progress.json",
                       run_dir=run_dir, workdir=self.workdir, study_dir=self.tmp)
        payloads.write("operator_pilot_result",
                       run_dir / "variants" / "3ec218d7cfcbe57f" / "run" / "result.json",
                       run_dir=run_dir, workdir=self.workdir, study_dir=self.tmp)
        if failed:
            summary = json.loads((run_dir / "summary.json").read_text())
            summary.update(failed=failed, samples=1 + failed)
            summary["counts"]["failed"] = failed
            (run_dir / "summary.json").write_text(json.dumps(summary))
            bad = run_dir / "variants" / "00000000deadbeef" / "run" / "result.json"
            bad.parent.mkdir(parents=True)
            bad.write_text(json.dumps({"status": "failed", "failure_code": "S003"}))

    def finish_optimize(self):
        (self.workdir / "optimization.json").write_text(json.dumps(
            {"status": "passed", "selection_mode": "direct"}))

    def finish_export(self):
        (self.workdir / "export").mkdir(exist_ok=True)
        (self.workdir / "export" / "export_manifest.json").write_text("{}")

    def finish_report(self):
        (self.workdir / "export" / "report").mkdir(parents=True, exist_ok=True)
        (self.workdir / "export" / "report" / "report.pdf").write_bytes(b"%PDF-1.4\n")

    def finish(self, stage):
        self.kill_all()
        if stage == "pilot":
            self.finish_pilot(self.widget.run_dir)
        else:
            getattr(self, "finish_%s" % stage)()

    def live_poll(self, stage):
        """A poll while the stage runs: nothing new is launched."""
        count = len(self.launches)
        view = self.widget.poll()
        self.assertEqual(len(self.launches), count, "launched while %s runs" % stage)
        self.assertEqual(self.widget.chain_stage, stage)
        self.assertTrue(self.widget.timer.isActive())
        return view

    def stop_record(self):
        path = self.workdir / "campaign" / "stopped.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def flag(self, args, name):
        return args[args.index(name) + 1]

    def fail_one(self):
        widget = self.widget
        widget.start()
        self.kill_all()
        self.finish_pilot(widget.run_dir, failed=1)
        done = payloads.load("operator_pilot_done")
        progress = dict(done["progress"], done=1, failed=1, total=2)
        self.overrides[("pilot", False)] = {"done": 1, "failed": 1, "total": 2,
                                            "progress": progress}
        return widget.poll()


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestChainAdvances(ChainCase):
    def check_args(self):
        (pilot_dir, pilot), (opt_dir, opt), (exp_dir, exp), (rep_dir, rep) = self.launches
        self.assertTrue(Path(pilot_dir).name.startswith("pilot-"))
        self.assertEqual(Path(pilot_dir).parent, self.workdir)
        self.assertEqual(pilot, ["--samples", "1", "--workers", "1",
                                 "--threads-per-worker", "1", "--timeout", "420",
                                 "--force"])
        self.assertEqual(opt_dir, str(self.workdir))
        self.assertEqual(opt, ["--optimize", "--optimize-samples", "6",
                               "--optimize-workers", "2", "--optimize-seed",
                               str(self.widget.seed_spin.value()),
                               "--threads-per-worker", "1", "--timeout", "420",
                               "--force"])
        self.assertEqual((exp_dir, exp), (str(self.workdir),
                                          ["--export", "--timeout", "420", "--force"]))
        self.assertEqual((rep_dir, rep), (str(self.workdir),
                                          ["--report", "--timeout", "420", "--force"]))

    def test_full_chain_with_real_payloads(self):
        widget = self.widget
        self.assertIsNotNone(widget.start())
        for index, stage in enumerate(("pilot", "optimize", "export", "report")):
            self.assertEqual(len(self.launches), index + 1, widget.stage_label.text())
            self.assertEqual(widget.chain_stage, stage)
            view = self.live_poll(stage)
            self.assertNotIn(view["state"], ("completed", "finished"))
            self.live_poll(stage)
            self.finish(stage)
            view = widget.poll()
            self.assertEqual(view["state"], "completed", widget.status_label.text())
        self.assertEqual(len(self.launches), 4)
        self.check_args()
        self.assertIn("chain complete: pilot ok, optimize ok, export ok, report ok",
                      widget.stage_label.text())
        self.assertIsNone(widget.chain)
        self.assertEqual(widget.state, "finished")
        self.assertFalse(widget.timer.isActive())
        self.assertEqual([item[:2] for item in widget.chain_results],
                         [("pilot", "completed"), ("optimize", "completed"),
                          ("export", "completed"), ("report", "completed")])
        # The finished payloads really were served: 'done' (pilot, optimize)
        # and None (export, report) with the process gone.
        finished = [item for item in self.served if item[1] in DONE.values()]
        self.assertEqual([(stage, state) for stage, _name, state in finished],
                         [("pilot", "done"), ("optimize", "done"),
                          ("export", None), ("report", None)])
        for _ in range(3):
            widget.poll()
        self.assertEqual(len(self.launches), 4, "nothing launches after the chain")

    def test_operator_regression_pilot_done_process_gone_launches_optimize(self):
        """G-109: pilot 1/1 done, alive False -> optimize (one poll)."""
        widget = self.widget
        widget.start()
        pilot_dir = Path(widget.run_dir)
        self.finish("pilot")
        payload = self.status(pilot_dir)
        self.assertEqual((payload["state"], payload["alive"], payload["done"],
                          payload["total"]), ("done", False, 1, 1))
        view = widget.poll()
        self.assertEqual(view["state"], "completed")
        self.assertEqual(len(self.launches), 2)
        where, args = self.launches[1]
        self.assertEqual(where, str(self.workdir))
        self.assertIn("--optimize", args)
        self.assertEqual(widget.chain_stage, "optimize")
        self.assertTrue(widget.timer.isActive(), "polls continue across the boundary")
        self.assertEqual(widget.chain_results[0][:2], ("pilot", "completed"))

    def test_launch_exception_message_and_clean_end(self):
        widget = self.widget
        self.fail_launch = "export"
        widget.start()
        self.finish("pilot")
        widget.poll()
        self.finish("optimize")
        view = widget.poll()  # export launch raises inside the chain
        self.assertEqual(view["state"], "completed")
        text = "start failed: export: OSError: launcher not found: /nowhere/optifem-run"
        self.assertEqual(widget.status_label.text(), text)
        self.assertEqual(widget.failure_label.text(), text)
        self.assertIn("chain stopped at export: " + text, widget.stage_label.text())
        self.assertIsNone(widget.chain)
        self.assertEqual(widget.state, "failed")
        self.assertFalse(widget.timer.isActive())
        self.assertEqual(widget.chain_results[-1][:3], ("export", "failed", "launch"))
        for _ in range(4):
            widget.poll()
        self.assertEqual(len(self.launches), 2)
        self.assertNotIn("chain paused", widget.stage_label.text())

    def test_refused_optimize_memory_stops_with_the_reason(self):
        widget = self.widget
        widget.start()
        self.finish("pilot")
        # The real guard (mesh_advisor.launch_plan) with a measured basis that
        # needs far more than the 3.5 GB available.
        self.memory = {"total": 15 * GiB, "available": int(3.5 * GiB)}
        heavy = {"k": 6000.0, "size": 8.0, "order": 1, "elements": 4.0e6,
                 "nodes": 1.4e6, "wall_time_s": 4.0, "volume_mm3": 300000.0,
                 "rows": 3, "source": "synthetic"}
        # Patch the module the widget actually uses (other tests may reload
        # OptiFEM.core modules, so the test's import can be a different object).
        advisor = sys.modules[type(widget).__module__].mesh_advisor
        with mock.patch.object(advisor, "calibration", return_value=heavy):
            plan = widget.memory_plan("optimize", 2)
            widget.poll()
        self.assertTrue(plan["refuse"], plan)
        self.assertEqual(len(self.launches), 1, (widget.status_label.text(), plan))
        self.assertIsNone(widget.chain)
        self.assertEqual(widget.state, "refused")
        self.assertIn("Start refused (memory)", widget.status_label.text())
        self.assertIn("chain stopped at optimize: Start refused (memory)",
                      widget.stage_label.text())
        self.assertEqual(widget.chain_results[-1][:2], ("optimize", "refused"))
        self.assertFalse(widget.timer.isActive())
        for _ in range(4):
            widget.poll()
        self.assertEqual(len(self.launches), 1)
        self.assertNotIn("chain paused", widget.stage_label.text())

    def test_stop_during_optimize_then_resume_to_export_and_report(self):
        widget = self.widget
        widget.start()
        self.finish("pilot")
        widget.poll()
        self.live_poll("optimize")
        widget.stop()
        widget.stop()  # the operator pressed Stop twice (2026-11-13)
        record = self.stop_record()
        self.assertEqual(record["stage"], "optimize")
        self.assertTrue(record["chain_active"], "a second Stop keeps the chain record")
        self.assertEqual([item[0] for item in record["chain_results"]], ["pilot"])
        for _ in range(4):
            widget.poll()
        self.assertEqual(len(self.launches), 2, "Stop is final: nothing launches")
        self.assertIn("Stopped by user: optimize", widget.status_label.text())
        self.assertNotIn("chain paused", widget.stage_label.text())

        widget.resume()
        self.assertEqual(len(self.launches), 3)
        where, args = self.launches[2]
        self.assertEqual(where, str(self.workdir))
        self.assertEqual(args, record["args"] + ["--resume"])
        self.assertEqual(widget.chain_stage, "optimize")
        self.live_poll("optimize")
        self.finish("optimize")
        widget.poll()
        self.assertEqual(len(self.launches), 4)
        self.assertEqual(self.launches[3][1], ["--export", "--timeout", "420", "--force"])
        self.finish("export")
        widget.poll()
        self.assertEqual(self.launches[4][1], ["--report", "--timeout", "420", "--force"])
        self.finish("report")
        widget.poll()
        self.assertEqual(len(self.launches), 5)
        self.assertIn("chain complete", widget.stage_label.text())
        self.assertEqual([item[0] for item in widget.chain_results],
                         ["pilot", "optimize", "export", "report"])

    def test_undecided_chain_is_paused_visibly_and_resume_works(self):
        widget = self.widget
        widget.start()
        pilot_dir = Path(widget.run_dir)
        self.finish("pilot")
        original = widget._advance_chain

        def broken(view):
            raise RuntimeError("decision bug")

        widget._advance_chain = broken
        for _ in range(2):
            widget.poll()
            self.assertIsNotNone(widget.chain, "paused too early")
            self.assertTrue(widget.timer.isActive())
        widget.poll()
        text = widget.stage_label.text()
        self.assertIn("chain paused: could not decide next step after pilot "
                      "(state completed)", text)
        self.assertIn("chain paused", widget.status_label.text())
        self.assertEqual(widget.state, "paused")
        self.assertFalse(widget.timer.isActive())
        self.assertIsNone(widget.chain)
        self.assertEqual(len(self.launches), 1)
        widget._advance_chain = original
        widget.resume()
        self.assertEqual(len(self.launches), 2)
        where, args = self.launches[1]
        self.assertEqual(where, str(pilot_dir))
        self.assertEqual(args[-1], "--resume")
        self.assertEqual(widget.chain_stage, "pilot")
        self.finish("pilot")
        widget.poll()
        self.assertEqual(len(self.launches), 3)
        self.assertIn("--optimize", self.launches[2][1])


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestPilotPartialFailure(ChainCase):
    MIN_SUCCESS = 0.5

    def test_within_min_success_fraction_continues(self):
        view = self.fail_one()
        self.assertEqual((view["done"], view["failed"], view["total"]), (1, 1, 2))
        self.assertEqual(len(self.launches), 2, self.widget.stage_label.text())
        self.assertIn("--optimize", self.launches[1][1])
        self.assertIn("pilot ok with 1 failed", self.widget.pilot_banner.text())
        self.assertEqual(self.widget.chain_results[0][3][:14], "ok with 1 fail")


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestPilotFailureBelowThreshold(ChainCase):
    MIN_SUCCESS = 0.9

    def test_below_min_success_fraction_stops_with_the_counts(self):
        self.fail_one()
        self.assertEqual(len(self.launches), 1)
        self.assertIsNone(self.widget.chain)
        self.assertIn("chain stopped at pilot in run: failed: 1 of 2 rows failed",
                      self.widget.stage_label.text())
        self.assertFalse(self.widget.timer.isActive())


if __name__ == "__main__":
    unittest.main(verbosity=2)
