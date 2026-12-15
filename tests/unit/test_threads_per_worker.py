"""T-227: 'Threads per worker' for the CalculiX solver.

- limit threads x workers <= cores and the 'leave 2 cores free'
  recommendation, for several core and worker counts;
- solve.run builds the ccx environment with the chosen thread count (1 by
  default);
- the value reaches every job: pilot/campaign (run_batch), optimize DOE,
  verify (one-at-a-time rule) and a resumed batch; the memory guard lowers
  workers but keeps the threads;
- CLI validation: an error over the limit, a warning over the recommendation;
- Run tab: spin maxima follow each other, the hint, Use recommended,
  persistence, an invalid saved setting clamped with a message, and the
  argv of every solving stage and of Resume.

Hermetic: fake launchers and a stub worker; nothing runs FreeCAD or ccx.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.cli import run_study  # noqa: E402
from OptiFEM.core import hardware, runner, solve  # noqa: E402
from OptiFEM.gui import run_tab as logic  # noqa: E402
from runner.childcmd import python_child  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "study_small"
STUB = ROOT / "tools" / "stub_variant.py"


def _qt_available():
    for name in ("PySide6", "PySide2"):
        try:
            __import__(name)
            return True
        except Exception:
            continue
    return False


class TestLimitMath(unittest.TestCase):
    def test_limit_and_recommendation_for_several_core_counts(self):
        # cores -> (recommended cores, max threads at 1/2/3 workers,
        #           recommended threads at 1/2/3 workers)
        table = {
            1: (1, (1, 1, 1), (1, 1, 1)),
            2: (1, (2, 1, 1), (1, 1, 1)),
            4: (2, (4, 2, 1), (2, 1, 1)),
            12: (10, (12, 6, 4), (10, 5, 3)),
            64: (62, (64, 32, 21), (62, 31, 20)),
        }
        for cores, (rec, maxima, recommended) in table.items():
            self.assertEqual(hardware.recommended_cores(cores), rec, cores)
            for workers, top, best in zip((1, 2, 3), maxima, recommended):
                self.assertEqual(hardware.max_threads(workers, cores), top,
                                 (cores, workers))
                self.assertEqual(hardware.recommended_threads(workers, cores), best,
                                 (cores, workers))
                self.assertLessEqual(top * workers, max(cores, workers))
                self.assertGreaterEqual(best, 1)
            self.assertEqual(hardware.max_workers_for(1, cores), cores)
            self.assertEqual(hardware.max_workers_for(cores + 5, cores), 1)

    def test_levels(self):
        self.assertEqual(hardware.thread_check(1, 1, 12)["level"], "ok")
        self.assertEqual(hardware.thread_check(5, 2, 12)["level"], "ok")
        self.assertEqual(hardware.thread_check(6, 2, 12)["level"], "warn")
        self.assertEqual(hardware.thread_check(4, 3, 12)["level"], "warn")
        check = hardware.thread_check(8, 2, 12)
        self.assertEqual(check["level"], "error")
        self.assertEqual(check["message"], "2 workers × 8 threads = 16 > 12 cores")
        self.assertEqual(hardware.thread_check(1, 1, 1)["level"], "ok")
        self.assertEqual(hardware.thread_check(2, 1, 1)["level"], "error")
        self.assertEqual(hardware.thread_check(1, 2, 2)["level"], "warn")
        self.assertEqual(hardware.thread_check(16, 4, 64)["level"], "warn")
        self.assertEqual(hardware.thread_check(17, 4, 64)["level"], "error")
        self.assertEqual(hardware.thread_check(15, 4, 64)["level"], "ok")

    def test_hint_text(self):
        self.assertEqual(hardware.hint_text(2, 3, 12),
                         "Uses 2 × 3 = 6 of 12 cores; recommended ≤ 10 "
                         "(leave 2 cores free)")

    def test_clamp(self):
        self.assertEqual(hardware.clamp_threads(2, 3, 12), (2, 3, None))
        threads, workers, note = hardware.clamp_threads(8, 2, 4)
        self.assertEqual((threads, workers), (2, 2))
        self.assertIn("exceeds the 4 cores", note)
        threads, workers, note = hardware.clamp_threads(3, 16, 12)
        self.assertEqual((threads, workers), (1, 12))
        self.assertIsNotNone(note)

    def test_verify_threads_rule(self):
        # One verify run at a time: min(cores - 2, threads x workers), >= 1.
        self.assertEqual(hardware.verify_threads(1, 3, 12), 3)
        self.assertEqual(hardware.verify_threads(2, 3, 12), 6)
        self.assertEqual(hardware.verify_threads(4, 3, 12), 10)
        self.assertEqual(hardware.verify_threads(1, 1, 1), 1)
        self.assertEqual(hardware.verify_threads(1, 1, 2), 1)
        self.assertEqual(hardware.verify_threads(16, 4, 64), 62)
        # Several verify runs at once share the budget; the limit still holds.
        self.assertEqual(hardware.verify_threads(2, 3, 12, parallel=3), 2)
        self.assertEqual(hardware.verify_threads(4, 3, 12, parallel=3), 3)

    def test_total_cores_is_usable_cores(self):
        self.assertEqual(hardware.total_cores(), hardware.usable_cores())


class TestCcxEnv(unittest.TestCase):
    VARS = ("OMP_NUM_THREADS", "CCX_NPROC_EQUATION_SOLVER",
            "CCX_NPROC_STIFFNESS", "CCX_NPROC_RESULTS", "NUMBER_OF_CPUS")

    def test_default_is_one(self):
        env = solve.ccx_env(base={"PATH": "/bin", "OMP_NUM_THREADS": "9"})
        for name in self.VARS:
            self.assertEqual(env[name], "1", name)
        self.assertEqual(env["PATH"], "/bin")

    def test_chosen_value(self):
        env = solve.ccx_env(3, base={})
        for name in self.VARS:
            self.assertEqual(env[name], "3", name)
        self.assertEqual(solve.ccx_env(0, base={})["OMP_NUM_THREADS"], "1")

    def test_run_passes_the_env_to_ccx(self):
        tmp = Path(tempfile.mkdtemp(prefix="t227-solve-"))
        try:
            inp = tmp / "job.inp"
            inp.write_text("*HEADING\n")
            seen = {}

            class Proc:
                returncode = 0
                pid = 1

                def __init__(self, args, env=None, **_kwargs):
                    seen["env"] = env
                    seen["args"] = args

                def communicate(self, timeout=None):
                    (tmp / "job.frd").write_text("")
                    return "", ""

            with mock.patch.object(solve, "find_ccx", return_value="/x/ccx"), \
                    mock.patch.object(solve.subprocess, "Popen", Proc):
                result = solve.run(inp, tmp)
                self.assertTrue(result.ok)
                self.assertEqual(seen["env"]["OMP_NUM_THREADS"], "1")
                solve.run(inp, tmp, threads=4)
                for name in self.VARS:
                    self.assertEqual(seen["env"][name], "4", name)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t227-"))
        shutil.copytree(FIXTURE, self.tmp / "study")
        self.study_path = self.tmp / "study" / "study.json"
        self.workdir = self.tmp / "run"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def jobs(self, root=None):
        root = Path(root or self.workdir)
        return [json.loads(path.read_text())
                for path in sorted(root.glob("variants/*/job.json"))]


class TestRunBatchPlumbing(Tmp):
    def batch(self, samples=3, workers=2, threads=1, resume=False, **kwargs):
        with mock.patch.object(hardware, "total_cores", return_value=12):
            return runner.run_batch(self.study_path, samples=samples,
                                    workers=workers, workdir=self.workdir,
                                    command=python_child(STUB), stub=True,
                                    resume=resume, threads_per_worker=threads,
                                    **kwargs)

    def test_default_one_thread(self):
        summary = self.batch()
        self.assertEqual(summary["threads_per_worker"], 1)
        self.assertTrue(all(job["threads_per_worker"] == 1 for job in self.jobs()))

    def test_jobs_progress_and_summary_carry_the_threads(self):
        summary = self.batch(threads=3)
        jobs = self.jobs()
        self.assertEqual(len(jobs), 3)
        self.assertTrue(all(job["threads_per_worker"] == 3 for job in jobs))
        self.assertEqual(summary["threads"],
                         {"threads_per_worker": 3, "workers": 2, "total_threads": 6,
                          "cores": 12, "recommended_max": 10})
        on_disk = json.loads((self.workdir / "summary.json").read_text())
        self.assertEqual(on_disk["threads"]["threads_per_worker"], 3)
        progress = runner.read_progress(self.workdir)
        self.assertEqual(progress["threads_per_worker"], 3)
        self.assertEqual(progress["total_threads"], 6)
        self.assertEqual(progress["cores"], 12)

    def test_pilot_shape_one_worker(self):
        summary = self.batch(samples=1, workers=1, threads=4)
        self.assertEqual(summary["threads"]["total_threads"], 4)
        self.assertEqual(self.jobs()[0]["threads_per_worker"], 4)

    def test_over_the_limit_is_refused(self):
        with self.assertRaises(ValueError) as ctx:
            self.batch(workers=2, threads=8)
        self.assertIn("2 workers × 8 threads = 16 > 12 cores", str(ctx.exception))

    def test_formula_workers_capped_to_the_threads(self):
        with mock.patch.object(hardware, "total_cores", return_value=12), \
                mock.patch.object(hardware, "worker_plan",
                                  return_value=(11, {"workers": 11,
                                                     "source": "formula"})):
            summary = runner.run_batch(self.study_path, samples=2, workers=None,
                                       workdir=self.workdir,
                                       command=python_child(STUB), stub=True,
                                       threads_per_worker=4)
        self.assertEqual(summary["workers"], 3)
        self.assertEqual(summary["threads"]["total_threads"], 12)

    def test_resume_rewrites_pending_jobs_with_the_threads(self):
        # A stopped batch left pending rows; the resumed one runs them with
        # its own thread count.
        from OptiFEM.core import study_db
        self.batch(samples=2, threads=1)
        self.assertTrue(all(job["threads_per_worker"] == 1 for job in self.jobs()))
        store = study_db.RunStore(self.workdir / "study.db")
        store.connection.execute("UPDATE runs SET status='pending'")
        store.connection.commit()
        store.close()
        self.batch(samples=2, threads=2, resume=True)
        self.assertTrue(all(job["threads_per_worker"] == 2 for job in self.jobs()))

    def test_memory_guard_reduction_keeps_the_threads(self):
        def guard(study, workers, **_kwargs):
            return 1, {"reduced": True, "workers": 1, "message": "fits 1 worker"}

        with mock.patch.object(runner, "memory_guard", side_effect=guard):
            summary = self.batch(samples=2, workers=3, threads=3, memory_check=True)
        self.assertEqual(summary["workers"], 1)
        self.assertEqual(summary["threads_per_worker"], 3)
        self.assertTrue(all(job["threads_per_worker"] == 3 for job in self.jobs()))

    def test_memory_guard_never_raises_workers(self):
        study = {"mesh": {"size": 2.5, "order": 1}}
        plan = {"reduced": True, "workers": 6, "message": "x"}
        with mock.patch.object(runner.mesh_advisor, "launch_plan", return_value=plan):
            workers, _plan = runner.memory_guard(study, 2, calib={"k": 1})
        self.assertEqual(workers, 2)


class TestOptimizePlumbing(Tmp):
    """_run_fea (optimize DOE, infill, verify) writes the threads into each job."""

    def setUp(self):
        super().setUp()
        self.study = run_study._study_load(self.study_path)
        self.saved = dict(run_study._MEMORY)

    def tearDown(self):
        run_study._MEMORY.clear()
        run_study._MEMORY.update(self.saved)
        super().tearDown()

    def fake_run_one(self, command, job_path, variant_dir, timeout, **_kwargs):
        result = Path(variant_dir) / "run" / "result.json"
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text(json.dumps({"status": "ok"}))
        return {"returncode": 0, "timed_out": False, "wall_time": 0.01,
                "peak_rss": 0, "log": "", "oom": False}

    def run_fea(self, where, values, workers, mesh_override=None):
        with mock.patch.object(runner, "_run_one", side_effect=self.fake_run_one), \
                mock.patch.object(runner, "cli_command", return_value=["x"]), \
                mock.patch.object(runner, "cli_path", return_value="x"), \
                mock.patch.object(hardware, "total_cores", return_value=12):
            return run_study._run_fea(self.study, self.study_path, values,
                                      self.workdir / where, workers,
                                      mesh_override=mesh_override)

    def values(self, count):
        return [{"Length": 10.0 + index} for index in range(count)]

    def test_doe_jobs_use_threads_per_worker(self):
        run_study._MEMORY.update({"threads_per_worker": 2, "stage_workers": 3,
                                  "resume": False, "timeout_s": 60})
        records = self.run_fea("doe", self.values(4), 3)
        self.assertEqual(len(records), 4)
        jobs = self.jobs(self.workdir / "doe")
        self.assertTrue(jobs and all(job["threads_per_worker"] == 2 for job in jobs))
        progress = runner.read_progress(self.workdir / "doe")
        self.assertEqual(progress["threads_per_worker"], 2)

    def test_single_verify_uses_the_one_at_a_time_rule(self):
        run_study._MEMORY.update({"threads_per_worker": 2, "stage_workers": 3,
                                  "resume": False, "timeout_s": 60})
        self.run_fea("verify", self.values(1), 3, mesh_override={"size": 4.0,
                                                                 "order": 1})
        jobs = self.jobs(self.workdir / "verify")
        self.assertEqual([job["threads_per_worker"] for job in jobs], [6])
        run_study._MEMORY.update({"threads_per_worker": 4})
        self.run_fea("verify2", self.values(1), 3, mesh_override={"size": 4.0,
                                                                  "order": 1})
        self.assertEqual(self.jobs(self.workdir / "verify2")[0]["threads_per_worker"],
                         10)

    def test_parallel_verify_keeps_the_limit(self):
        run_study._MEMORY.update({"threads_per_worker": 2, "stage_workers": 3,
                                  "resume": False, "timeout_s": 60})
        self.run_fea("verify", self.values(5), 3, mesh_override={"size": 4.0,
                                                                 "order": 1})
        jobs = self.jobs(self.workdir / "verify")
        self.assertEqual({job["threads_per_worker"] for job in jobs}, {2})

    def test_threads_for_phase(self):
        with mock.patch.object(hardware, "total_cores", return_value=12):
            self.assertEqual(run_study.threads_for_phase(3, 50, threads=2), 2)
            self.assertEqual(run_study.threads_for_phase(
                3, 1, verify=True, threads=2, stage_workers=3), 6)
            self.assertEqual(run_study.threads_for_phase(
                1, 1, verify=True, threads=1, stage_workers=1), 1)

    def test_optimization_metadata(self):
        run_study._MEMORY["threads"] = run_study._threads_metadata(2, 3, cores=12)
        self.workdir.mkdir(parents=True, exist_ok=True)
        run_study._write_optimization(self.workdir, {}, "direct", "study")
        payload = json.loads((self.workdir / "optimization.json").read_text())
        self.assertEqual(payload["threads"]["threads_per_worker"], 2)
        self.assertEqual(payload["threads"]["total_threads"], 6)
        self.assertEqual(payload["threads"]["verify_threads"], 6)
        run_study._MEMORY["threads"] = None


class TestCli(unittest.TestCase):
    def main(self, argv):
        err = io.StringIO()
        code = None
        with mock.patch.object(hardware, "total_cores", return_value=12), \
                contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                code = run_study.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, err.getvalue()

    def test_over_the_limit_errors_with_the_numbers(self):
        code, err = self.main(["--study", "/nonexistent/study.json", "--workers", "2",
                               "--threads-per-worker", "8"])
        self.assertEqual(code, 2)
        self.assertIn("2 workers × 8 threads = 16 > 12 cores", err)
        code, err = self.main(["--optimize", "--study", "/nonexistent/study.json",
                               "--optimize-workers", "3",
                               "--threads-per-worker", "5"])
        self.assertEqual(code, 2)
        self.assertIn("3 workers × 5 threads = 15 > 12 cores", err)

    def test_zero_is_an_error(self):
        code, err = self.main(["--study", "/nonexistent/study.json",
                               "--threads-per-worker", "0"])
        self.assertEqual(code, 2)
        self.assertIn("at least 1", err)

    def test_over_the_recommendation_warns_only(self):
        _code, err = self.main(["--detach", "--workers", "2",
                                "--threads-per-worker", "6"])
        self.assertIn("WARNING --threads-per-worker: 2 workers × 6 threads = "
                      "12 cores > 10 recommended", err)
        self.assertNotIn("> 12 cores", err)

    def test_status_is_not_validated(self):
        tmp = Path(tempfile.mkdtemp(prefix="t227-cli-"))
        try:
            code, err = self.main(["--status", "--workdir", str(tmp),
                                   "--threads-per-worker", "99"])
            self.assertNotIn("threads", err)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_detach_forwards_and_records(self):
        class Args:
            study = str(ROOT / "study.json")
            samples, workers, seed = 2, 2, 0
            resume = False
            keep_bulk = None
            stub_script = None
            mesh_size = None
            mesh_order = None
            allow_memory_overcommit = False
            threads_per_worker = 3

        command = run_study._detach_command(Args, Path("/x"))
        index = command.index("--threads-per-worker")
        self.assertEqual(command[index + 1], "3")
        Args.threads_per_worker = 1
        self.assertNotIn("--threads-per-worker", run_study._detach_command(Args, Path("/x")))

    def test_stage_record_has_the_threads(self):
        tmp = Path(tempfile.mkdtemp(prefix="t227-stage-"))
        saved = dict(run_study._THREADS)
        try:
            run_study._THREADS.clear()
            run_study._THREADS.update(run_study._threads_metadata(2, 2, cores=12))
            run_study._record_stage(tmp, "campaign", ["x"])
            record = json.loads((tmp / "campaign" / "stage.json").read_text())
            self.assertEqual(record["threads"]["threads_per_worker"], 2)
            self.assertEqual(record["threads"]["total_threads"], 4)
        finally:
            run_study._THREADS.clear()
            run_study._THREADS.update(saved)
            shutil.rmtree(tmp, ignore_errors=True)


class TestTabLogic(unittest.TestCase):
    def test_settings_whitelist_keeps_the_threads(self):
        tmp = Path(tempfile.mkdtemp(prefix="t227-settings-"))
        try:
            study = tmp / "study.json"
            study.write_text("{}")
            logic.save_ui_settings(study, {"threads_per_worker": 3, "workers": 2})
            self.assertEqual(logic.load_ui_settings(study)["threads_per_worker"], 3)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_progress_label_shows_the_threads(self):
        payload = {"progress": {"phase": "verify", "total": 1, "done": 0,
                                "running": 1, "workers": 1,
                                "threads_per_worker": 6}}
        label = logic.progress_display("optimize", payload)["label"]
        self.assertIn("workers 1 × 6 threads", label)
        payload["progress"].pop("threads_per_worker")
        self.assertIn("workers 1", logic.progress_display("optimize", payload)["label"])


# ------------------------------------------------------------ Run tab (Qt)
@unittest.skipUnless(_qt_available(), "PySide not available")
class TestThreadsWidget(FakeMeminfoMixin, unittest.TestCase):
    CORES = 12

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
        self.tmp = Path(tempfile.mkdtemp(prefix="t227-gui-"))
        self.path = write_study(self.tmp, make_study())
        self.workdir = self.tmp / "run"
        self.workdir.mkdir()
        self.launches = []
        self.procs = []
        self.widgets = []
        self.widget = self.make()

    def make(self, cores=None):
        from OptiFEM.gui import run_widget

        def launcher(study_path, workdir, args, runner=None):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                    start_new_session=True)
            self.procs.append(proc)
            self.launches.append((str(workdir), list(args)))
            return proc.pid, ["optifem-run", "run_study.py", "--study", str(study_path),
                              "--workdir", str(workdir)] + list(args)

        def stopper(directory, runner=None):
            self.kill_all()
            return True, "stopped campaign; killed pids []; remaining none"

        widget = run_widget.Run.create(
            None, self.path, self.workdir,
            status_fn=lambda *a, **k: {"state": "running", "phase": "preflight",
                                       "done": 0, "total": 1, "alive": True},
            launcher=launcher, stopper=stopper,
            memory_info=lambda: {"total": 64 * 1024 ** 3, "available": 48 * 1024 ** 3},
            opener=lambda path: True, cores=cores or self.CORES)
        widget.watch_timer.stop()
        self.widgets.append(widget)
        return widget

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
        super().tearDown()

    def kill_all(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_default_is_one_thread(self):
        self.assertEqual(self.widget.threads_spin.value(), 1)
        self.assertEqual(self.widget.settings()["threads_per_worker"], 1)

    def test_spin_maxima_follow_each_other(self):
        widget = self.widget
        widget.workers_spin.setValue(3)
        self.assertEqual(widget.threads_spin.maximum(), 4)
        widget.threads_spin.setValue(4)
        self.assertEqual(widget.workers_spin.maximum(), 3)
        widget.threads_spin.setValue(2)
        self.assertEqual(widget.workers_spin.maximum(), 6)
        widget.workers_spin.setValue(5)
        self.assertEqual(widget.threads_spin.maximum(), 2)
        widget.threads_spin.setValue(1)
        self.assertEqual(widget.workers_spin.maximum(), 12)
        # The spins can not exceed the limit.
        widget.workers_spin.setValue(4)
        widget.threads_spin.setValue(99)
        self.assertEqual(widget.threads_spin.value(), 3)

    def test_hint_and_styles(self):
        from OptiFEM.gui import run_widget
        widget = self.widget
        widget.workers_spin.setValue(2)
        widget.threads_spin.setValue(3)
        # T-234: compact usage inline, the full hint in the tooltip.
        self.assertEqual(widget.threads_hint_label.text(), "6 / 12 cores")
        self.assertEqual(widget.threads_hint_label.toolTip(),
                         "Uses 3 × 2 = 6 of 12 cores; recommended ≤ 10 "
                         "(leave 2 cores free)")
        self.assertEqual(widget.threads_hint_label.styleSheet(), "")
        widget.threads_spin.setValue(6)
        self.assertEqual(widget.thread_level, "warn")
        self.assertEqual(widget.threads_hint_label.styleSheet(), run_widget.NOTE_STYLE)
        check = widget.update_thread_limits(threads=8, workers=2)
        self.assertEqual(check["level"], "error")
        self.assertEqual(widget.threads_hint_label.styleSheet(), run_widget.ERROR_STYLE)
        self.assertIn("16 > 12 cores", widget.threads_hint_label.text())

    def test_use_recommended(self):
        widget = self.widget
        widget.workers_spin.setValue(3)
        self.assertEqual(widget.use_recommended_threads(), 3)
        self.assertEqual(widget.threads_spin.value(), 3)
        widget.workers_spin.setValue(1)
        widget.threads_recommended_button.click()
        self.assertEqual(widget.threads_spin.value(), 10)
        widget.workers_spin.setValue(1)
        self.assertEqual(widget.thread_level, "ok")

    def test_persistence_round_trip(self):
        widget = self.widget
        widget.workers_spin.setValue(2)
        widget.threads_spin.setValue(4)
        widget.save_settings()
        saved = logic.load_ui_settings(self.path)
        self.assertEqual(saved["threads_per_worker"], 4)
        again = self.make()
        self.assertEqual((again.workers_spin.value(), again.threads_spin.value()), (2, 4))
        self.assertEqual(again.threads_note, "")

    def test_invalid_saved_setting_is_clamped_with_a_message(self):
        from OptiFEM.gui import run_widget
        settings = logic.load_ui_settings(self.path)
        settings.update({"workers": 2, "threads_per_worker": 8})
        logic.settings_path(self.path).write_text(json.dumps(settings))
        small = self.make(cores=4)
        self.assertEqual((small.workers_spin.value(), small.threads_spin.value()),
                         (2, 2))
        self.assertIn("exceeds the 4 cores", small.threads_hint_label.text())
        self.assertIn("clamped to 2 workers × 2 threads",
                      small.threads_hint_label.text())
        self.assertEqual(small.threads_hint_label.styleSheet(), run_widget.ERROR_STYLE)
        # A user edit retires the note.
        small.threads_spin.setValue(1)
        self.assertNotIn("exceeds", small.threads_hint_label.text())

    def test_every_solving_stage_carries_the_threads(self):
        widget = self.widget
        widget.workers_spin.setValue(3)
        widget.threads_spin.setValue(2)
        settings = widget.settings()
        for stage in ("pilot", "campaign", "optimize"):
            args = widget._stage_args(stage, dict(settings, mode=stage))
            index = args.index("--threads-per-worker")
            self.assertEqual(args[index + 1], "2", stage)
            self.assertEqual(args[-2], "--timeout")
        for stage in ("export", "report"):
            self.assertNotIn("--threads-per-worker",
                             widget._stage_args(stage, dict(settings, mode=stage)))

    def test_memory_cut_keeps_the_threads(self):
        widget = self.widget
        widget.workers_spin.setValue(4)
        widget.threads_spin.setValue(2)
        widget.mode_buttons["optimize"].setChecked(True)
        widget.memory_plan = lambda stage, workers: {
            "reduced": True, "workers": 2, "message": "fits 2 workers"}
        allowed, settings = widget._memory_gate("optimize", widget.settings())
        self.assertTrue(allowed)
        args = widget._stage_args("optimize", settings)
        self.assertEqual(args[args.index("--optimize-workers") + 1], "2")
        self.assertEqual(args[args.index("--threads-per-worker") + 1], "2")

    def test_resume_relaunches_with_the_recorded_threads(self):
        widget = self.widget
        widget.workers_spin.setValue(2)
        widget.threads_spin.setValue(3)
        widget.chain_check.setChecked(False)
        widget.mode_buttons["pilot"].setChecked(True)
        widget.start()
        _where, args = self.launches[-1]
        self.assertEqual(args[args.index("--threads-per-worker") + 1], "3")
        widget.stop()
        # The operator changes the setting before Resume: the stopped stage
        # still continues exactly as it was launched.
        widget.threads_spin.setValue(1)
        widget.resume()
        _where, args = self.launches[-1]
        self.assertEqual(args[-1], "--resume")
        self.assertEqual(args[args.index("--threads-per-worker") + 1], "3")


if __name__ == "__main__":
    unittest.main(verbosity=2)
