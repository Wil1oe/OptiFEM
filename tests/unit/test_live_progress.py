"""T-226 (G-108): live progress and time remaining.

- progress.json is written atomically per store and read back;
- --status reads the progress file of the right store per stage (pilot
  run_dir, doe, verify, campaign workdir) and never the whole accumulated
  store; resumed rows count as done ('reused');
- ETA = remaining / workers x median of the last finished samples (monotonic),
  with a verify phase, a range, a pre-first-sample estimate and a suspend
  that does not age the heartbeat;
- GUI model: bar and label through pilot -> optimize DOE -> verify ->
  export -> report, never 0/0 while running; the DOE label is visible.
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

from OptiFEM.cli import run_study  # noqa: E402
from OptiFEM.core import runner, study_db  # noqa: E402
from OptiFEM.gui import run_tab as logic  # noqa: E402
from runner.childcmd import python_child  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "study_small"
STUB = ROOT / "tools" / "stub_variant.py"


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t226-"))
        self.sleepers = []

    def tearDown(self):
        for proc in self.sleepers:
            proc.kill()
            proc.wait()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def live_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.sleepers.append(proc)
        return proc.pid


class TestProgressFile(Tmp):
    def test_atomic_write_and_read(self):
        clock = FakeClock()
        tracker = runner.ProgressTracker(self.tmp / "doe", "optimize",
                                         ["a", "b", "c"], root=self.tmp,
                                         token="T", mesh="8 mm, order 1",
                                         workers=2, clock=clock, heartbeat_s=0)
        tracker.begin()
        path = runner.progress_path(self.tmp / "doe")
        self.assertTrue(path.is_file())
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()),
                         ["progress.json"], "no temp file left behind")
        tracker.start("a")
        clock.advance(30)
        tracker.finish("a", "done")
        tracker.start("b")
        payload = runner.read_progress(self.tmp / "doe")
        self.assertEqual((payload["total"], payload["done"], payload["running"],
                          payload["pending"]), (3, 1, 1, 1))
        self.assertEqual(payload["phase"], "doe")
        self.assertEqual(payload["sample_times"], [30.0])
        self.assertEqual(payload["token"], "T")
        tracker.release("b")
        tracker.close("stopped")
        payload = runner.read_progress(path)
        self.assertEqual((payload["running"], payload["pending"], payload["state"]),
                         (0, 2, "stopped"))

    def test_garbage_is_not_progress(self):
        path = runner.progress_path(self.tmp)
        path.parent.mkdir(parents=True)
        path.write_text("{half")
        self.assertIsNone(runner.read_progress(self.tmp))
        path.write_text(json.dumps({"schema": "other"}))
        self.assertIsNone(runner.read_progress(self.tmp))

    def test_reused_rows_count_as_done(self):
        tracker = runner.ProgressTracker(
            self.tmp, "campaign", ["a", "b", "c", "d"],
            initial={"a": "done", "b": "done", "c": "failed", "zz": "done"},
            heartbeat_s=0).begin()
        payload = runner.read_progress(self.tmp)
        self.assertEqual((payload["total"], payload["done"], payload["failed"],
                          payload["reused"], payload["pending"]), (4, 2, 1, 2, 1))
        tracker.close()

    def test_resume_keeps_measured_times_of_the_same_stage(self):
        first = runner.ProgressTracker(self.tmp, "campaign", ["a", "b"],
                                       mesh="8 mm", heartbeat_s=0).begin()
        first.finish("a", "done", 12.0)
        first.close("stopped")
        second = runner.ProgressTracker(self.tmp, "campaign", ["a", "b"],
                                        mesh="8 mm", initial={"a": "done"},
                                        heartbeat_s=0).begin()
        self.assertEqual(second.sample_times, [12.0])
        other_mesh = runner.ProgressTracker(self.tmp, "campaign", ["a", "b"],
                                            mesh="3 mm", heartbeat_s=0)
        self.assertEqual(other_mesh.sample_times, [])
        second.close()

    def test_heartbeat_advances(self):
        tracker = runner.ProgressTracker(self.tmp, "campaign", ["a"],
                                         heartbeat_s=0.05).begin()
        time.sleep(0.3)
        tracker.close()
        self.assertGreaterEqual(runner.read_progress(self.tmp)["heartbeat"], 2)


class TestEta(unittest.TestCase):
    def test_median_of_the_last_ten_over_workers(self):
        times = [500.0] * 5 + [60.0] * 10   # an early slow patch is forgotten
        eta = runner.eta_estimate(12, 3, times)
        self.assertEqual(eta["basis"], "measured")
        self.assertEqual(eta["median_s"], 60.0)
        self.assertAlmostEqual(eta["eta_s"], 12 * 60.0 / 3)
        self.assertEqual(eta["low_s"], eta["high_s"])

    def test_effective_workers_never_exceed_remaining(self):
        eta = runner.eta_estimate(1, 4, [100.0, 100.0, 100.0])
        self.assertAlmostEqual(eta["eta_s"], 100.0)

    def test_running_samples_already_spent_time(self):
        eta = runner.eta_estimate(2, 2, [100.0] * 3, inflight=[40.0, 70.0])
        self.assertAlmostEqual(eta["eta_s"], (200.0 - 110.0) / 2)

    def test_range_when_samples_vary(self):
        eta = runner.eta_estimate(10, 1, [20.0, 40.0, 30.0, 60.0, 25.0, 50.0])
        self.assertLess(eta["low_s"], eta["eta_s"])
        self.assertGreater(eta["high_s"], eta["eta_s"])

    def test_estimate_before_the_first_sample(self):
        eta = runner.eta_estimate(8, 2, [], prior_s=30.0, prior_source="mesh estimate")
        self.assertEqual(eta["basis"], "estimate")
        self.assertAlmostEqual(eta["eta_s"], 120.0)
        none = runner.eta_estimate(8, 2, [])
        self.assertIsNone(none["eta_s"])
        self.assertIn("no sample finished", none["reason"])

    def test_verify_phase_is_added(self):
        later = [{"total": 1, "workers": 1, "scale": 3.375}]
        eta = runner.eta_estimate(4, 2, [10.0] * 4, later=later)
        self.assertAlmostEqual(eta["eta_s"], 4 * 10.0 / 2 + 33.75, places=1)
        # DOE finished, the fit runs: only the verify phase is left.
        eta = runner.eta_estimate(0, 2, [10.0] * 4, later=later)
        self.assertAlmostEqual(eta["eta_s"], 33.75, places=1)

    def test_after_suspend_uses_the_monotonic_clock(self):
        clock = FakeClock(5000.0)
        tmp = Path(tempfile.mkdtemp(prefix="t226-eta-"))
        try:
            tracker = runner.ProgressTracker(tmp, "campaign", ["a", "b", "c"],
                                             clock=clock, heartbeat_s=0).begin()
            tracker.start("a")
            clock.advance(60)
            tracker.finish("a", "done")
            tracker.start("b")
            clock.advance(10)
            tracker.beat()
            payload = runner.read_progress(tmp)
            # The laptop slept 3 h: wall time moved, the monotonic clock did not.
            payload["updated_epoch"] = time.time() - 3 * 3600
            view = runner.progress_view(payload, now_mono=clock.now + 5,
                                        current_boot=payload["boot_id"])
            self.assertLess(view["heartbeat_age_s"], 10)
            self.assertLess(view["heartbeat_age_s"], run_study.STALE_SECONDS)
            # b ran 15 s of its 60 s; c has not started: (60 - 15 + 60) / 1
            self.assertAlmostEqual(view["eta_s"], 105.0)
            tracker.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_overall_is_time_weighted(self):
        phases = [{"total": 10, "done": 10, "workers": 2, "scale": 1.0},
                  {"total": 1, "done": 0, "workers": 1, "scale": 10.0}]
        self.assertAlmostEqual(runner.overall_fraction(phases), 5.0 / 15.0)


def _progress(store, root, token, stage="optimize", total=8, done=0, failed=0,
              running=0, state="running", plan=None, plan_id=None, pid=None,
              started=None, times=None, workers=2):
    tracker = runner.ProgressTracker(store, stage, ["h%d" % i for i in range(total)],
                                     root=root, token=token, workers=workers,
                                     plan=plan, heartbeat_s=0,
                                     extra={"plan_id": plan_id} if plan_id else None)
    names = list(tracker.status)
    for name in names[:done]:
        tracker.status[name] = "done"
    for name in names[done:done + failed]:
        tracker.status[name] = "failed"
    for name in names[done + failed:done + failed + running]:
        tracker.status[name] = "running"
        tracker.running_since[name] = tracker.clock()
    tracker.sample_times = list(times or [])
    tracker.state = state
    if pid:
        tracker.meta["pid"] = pid
    if started:
        tracker.meta["started_epoch"] = started
    tracker.write()
    return runner.read_progress(store)


def _stage(workdir, stage, token, pid, started=None, argv=None, resume=False):
    path = Path(workdir) / "campaign" / "stage.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"stage": stage, "token": token, "pid": pid,
                                "started_epoch": started or time.time(),
                                "argv": argv or [], "resume": resume}))


class TestStatusReadsTheRightStore(Tmp):
    PLAN = [{"id": "doe", "phase": "doe", "total": 8, "workers": 2, "scale": 1.0},
            {"id": "verify", "phase": "verify", "total": 1, "workers": 1,
             "scale": 3.375}]

    def setUp(self):
        super().setUp()
        self.workdir = (self.tmp / "run").resolve()
        self.workdir.mkdir()
        # An earlier optimize left 40 rows of another mesh in doe/study.db.
        store = study_db.RunStore(self.workdir / "doe" / "study.db")
        for index in range(40):
            store.enqueue({"x": 100 + index})
            row = store.get(study_db.canonical_hash({"x": 100 + index}))
            store.finish(row["run_id"], "done", wall_time=5.0)
        store.close()

    def test_optimize_doe_phase(self):
        pid = self.live_pid()
        _stage(self.workdir, "optimize", "T", pid)
        _progress(self.workdir / "doe", self.workdir, "T", done=3, failed=1,
                  running=2, plan=self.PLAN, plan_id="doe", pid=pid,
                  times=[30.0, 31.0, 29.0, 30.0])
        payload = run_study._status_payload(self.workdir)
        self.assertEqual(payload["state"], "running")
        self.assertEqual((payload["phase"], payload["done"], payload["failed"],
                          payload["total"], payload["running"]), ("doe", 3, 1, 8, 2))
        progress = payload["progress"]
        self.assertEqual([row["id"] for row in progress["phases"]], ["doe", "verify"])
        self.assertGreater(progress["eta_s"], 30.0 * 4 / 2)  # + verify phase
        self.assertGreater(progress["overall"], 0.0)
        self.assertLess(progress["overall"], 0.5)
        doe = [s for s in payload["stores"] if s["store"] == "doe"][0]
        self.assertEqual(doe["counts"]["total"], 40)
        self.assertTrue(doe["progress"])

    def test_optimize_verify_phase(self):
        pid = self.live_pid()
        _stage(self.workdir, "optimize", "T", pid)
        _progress(self.workdir / "doe", self.workdir, "T", done=8, state="finished",
                  plan=self.PLAN, plan_id="doe", pid=pid, started=time.time() - 50)
        _progress(self.workdir / "verify", self.workdir, "T", total=1, running=1,
                  plan=self.PLAN, plan_id="verify", pid=pid, workers=1)
        payload = run_study._status_payload(self.workdir)
        self.assertEqual((payload["phase"], payload["done"], payload["total"]),
                         ("verify", 0, 1))
        rows = {row["id"]: row for row in payload["progress"]["phases"]}
        self.assertEqual((rows["doe"]["done"], rows["doe"]["total"]), (8, 8))

    def test_between_phases_is_still_running(self):
        pid = self.live_pid()
        _stage(self.workdir, "optimize", "T", pid)
        _progress(self.workdir / "doe", self.workdir, "T", done=8, state="finished",
                  plan=self.PLAN, plan_id="doe", pid=pid, times=[10.0] * 8)
        payload = run_study._status_payload(self.workdir)
        self.assertEqual(payload["state"], "running")
        self.assertAlmostEqual(payload["eta_s"], 33.75, places=1)

    def test_older_token_is_ignored(self):
        pid = self.live_pid()
        _progress(self.workdir / "doe", self.workdir, "OLD", done=8, state="finished",
                  started=time.time() - 3600)
        _stage(self.workdir, "optimize", "NEW", pid)
        payload = run_study._status_payload(self.workdir)
        self.assertEqual(payload["state"], "running")
        self.assertTrue(payload["indeterminate"])
        self.assertNotIn("progress", payload)

    def test_pilot_run_dir_is_its_own(self):
        pid = self.live_pid()
        pilot = self.workdir / "pilot-x"
        _stage(pilot, "campaign", "P", pid)
        _progress(pilot, pilot, "P", stage="campaign", total=1, running=1, pid=pid,
                  workers=1)
        payload = run_study._status_payload(pilot)
        self.assertEqual((payload["done"], payload["total"], payload["running"]),
                         (0, 1, 1))
        # The workdir status never picks the pilot's progress file.
        self.assertEqual(run_study._progress_files(self.workdir), [])

    def test_export_is_indeterminate(self):
        pid = self.live_pid()
        _stage(self.workdir, "export", "E", pid)
        payload = run_study._status_payload(self.workdir)
        self.assertEqual(payload["state"], "running")
        self.assertTrue(payload["indeterminate"])
        self.assertEqual(payload["total"], 0)

    def test_killed_stage_shows_no_running_samples(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        _stage(self.workdir, "optimize", "T", dead.pid)
        _progress(self.workdir / "doe", self.workdir, "T", done=3, running=2,
                  plan=self.PLAN, plan_id="doe", pid=dead.pid)
        payload = run_study._status_payload(self.workdir)
        self.assertNotEqual(payload["state"], "running")
        self.assertEqual((payload["done"], payload["running"], payload["pending"]),
                         (3, 0, 5))
        self.assertIsNone(payload["eta_s"])

    def test_resume_shows_the_stopped_counts_at_once(self):
        _progress(self.workdir / "doe", self.workdir, "OLD", done=5, state="stopped",
                  plan=self.PLAN, plan_id="doe", started=time.time() - 600)
        pid = self.live_pid()
        _stage(self.workdir, "optimize", "NEW", pid, resume=True)
        payload = run_study._status_payload(self.workdir)
        self.assertEqual((payload["done"], payload["total"]), (5, 8))


class TestRunBatchCounts(Tmp):
    def setUp(self):
        super().setUp()
        shutil.copytree(FIXTURE, self.tmp / "study")
        self.study_path = self.tmp / "study" / "study.json"
        self.workdir = self.tmp / "run"

    def batch(self, samples, resume=False, token="T"):
        return runner.run_batch(self.study_path, samples=samples, workers=2,
                                workdir=self.workdir, command=python_child(STUB),
                                stub=True, resume=resume, progress_token=token)

    def test_counts_ignore_rows_of_other_runs(self):
        store = study_db.RunStore(self.workdir / "study.db")
        for index in range(30):
            store.enqueue({"other": index})
            row = store.get(study_db.canonical_hash({"other": index}))
            store.finish(row["run_id"], "done", wall_time=1.0)
        store.close()
        self.batch(3)
        payload = runner.read_progress(self.workdir)
        self.assertEqual((payload["total"], payload["done"], payload["reused"]),
                         (3, 3, 0))
        self.assertEqual(payload["state"], "finished")
        self.assertEqual(len(payload["sample_times"]), 3)
        self.assertEqual(payload["token"], "T")

    def test_resumed_rows_count_as_done(self):
        self.batch(4)
        store = study_db.RunStore(self.workdir / "study.db")
        with store.connection:
            store.connection.execute(
                "UPDATE runs SET status='pending' WHERE run_id IN (3, 4)")
        store.close()
        self.batch(4, resume=True, token="R")
        payload = runner.read_progress(self.workdir)
        self.assertEqual((payload["total"], payload["done"], payload["reused"]),
                         (4, 4, 2))

    def test_db_fallback_is_filtered_to_this_run(self):
        store = study_db.RunStore(self.workdir / "study.db")
        for index in range(30):
            store.enqueue({"other": index})
            row = store.get(study_db.canonical_hash({"other": index}))
            store.finish(row["run_id"], "done", wall_time=1.0)
        store.close()
        with study_db.connect_readonly(self.workdir / "study.db") as con:
            con.execute("select 1").fetchall()
        start = time.time() + 2
        stage = {"started_epoch": start, "started_at": "now",
                 "argv": ["--samples", "3"]}
        counts = run_study._run_counts(self.workdir, stage)
        self.assertEqual(counts["total"], 0)
        whole = run_study._run_counts(self.workdir, None)
        self.assertEqual(whole["total"], 30)

    def test_idle_store_read_leaves_no_wal(self):
        store = study_db.RunStore(self.workdir / "study.db")
        store.enqueue({"x": 1})
        store.close()
        for suffix in ("-wal", "-shm"):
            Path(str(self.workdir / "study.db") + suffix).unlink(missing_ok=True)
        study_db.status_counts(self.workdir / "study.db")
        run_study._db_state(self.workdir)
        self.assertFalse(Path(str(self.workdir / "study.db") + "-wal").exists())
        self.assertFalse(Path(str(self.workdir / "study.db") + "-shm").exists())


class TestGuiModel(unittest.TestCase):
    PLAN = TestStatusReadsTheRightStore.PLAN

    def chain(self, stage, payload, index):
        return logic.progress_display(stage, payload, index, 4, elapsed=75)

    def test_pilot_optimize_verify_export_report(self):
        labels = []
        pilot = {"state": "running", "progress": {
            "phase": "campaign", "total": 1, "done": 0, "running": 1, "workers": 1,
            "eta_s": None, "eta_reason": "no sample finished yet"}}
        view = self.chain("pilot", pilot, 0)
        labels.append(view["label"])
        self.assertIn("Stage 1/4 pilot", view["label"])
        self.assertIn("starting… (meshing first sample)", view["label"])
        doe = {"state": "running", "progress": {
            "phase": "doe", "total": 96, "done": 35, "failed": 2, "running": 3,
            "workers": 3, "eta_s": 1440.0, "eta_low_s": 1440.0,
            "eta_high_s": 1440.0, "eta_basis": "measured", "median_s": 41,
            "eta_samples": 10, "overall": 0.35}}
        view = self.chain("optimize", doe, 1)
        labels.append(view["label"])
        self.assertEqual(view["label"], "Stage 2/4 optimize · Optimize · DOE 37/96 "
                         "(2 failed, 3 running, workers 3) · ~24 min left")
        self.assertEqual(view["value"], 35)
        self.assertFalse(view["busy"])
        self.assertIn("median 41 s/sample", view["eta"])
        verify = {"state": "running", "progress": {
            "phase": "verify", "total": 1, "done": 0, "running": 1, "workers": 1,
            "eta_s": 1200.0, "eta_low_s": 1000.0, "eta_high_s": 1500.0,
            "eta_basis": "estimate", "median_s": 1200, "overall": 0.8}}
        view = self.chain("optimize", verify, 1)
        labels.append(view["label"])
        self.assertIn("verify 0/1", view["label"])
        self.assertIn("~17–25 min left (estimate)", view["label"])
        self.assertEqual(view["value"], 80)
        for stage, index in (("export", 2), ("report", 3)):
            view = self.chain(stage, {"state": "running", "indeterminate": True}, index)
            labels.append(view["label"])
            self.assertTrue(view["busy"])
            self.assertIn("working…", view["label"])
            self.assertIn("0:01:15", view["label"])
        for label in labels:
            self.assertNotIn("0/0", label)

    def test_never_zero_over_zero_before_the_first_count(self):
        view = logic.progress_display("optimize", {"state": "running", "total": 0})
        self.assertTrue(view["busy"])
        self.assertNotIn("0/0", view["label"])
        self.assertIn("starting… (meshing first sample)", view["label"])

    def test_eta_hidden_with_a_reason(self):
        text = logic.eta_detail({"eta_s": None, "eta_reason": "no sample finished "
                                 "yet and no mesh estimate"})
        self.assertIn("n/a", text)
        self.assertIn("no mesh estimate", text)

    def test_final_counts_sum_the_optimize_phases(self):
        payload = {"progress": {"phases": [
            {"id": "doe", "total": 24, "done": 22, "failed": 2, "state": "finished"},
            {"id": "verify", "total": 1, "done": 1, "failed": 0, "state": "finished"},
            {"id": "x", "total": 9, "done": 0, "failed": 0, "state": "planned"}]}}
        self.assertEqual(logic.stage_counts(payload),
                         {"done": 23, "failed": 2, "total": 25})
        self.assertIsNone(logic.stage_counts({"done": 1}))


class TestWidgetDoeLabel(unittest.TestCase):
    def test_doe_label_is_visible_with_live_counts(self):
        try:
            from OptiFEM.gui import run_widget
            QtCore, QtWidgets, _QtGui = run_widget._qt()
        except Exception as exc:  # host without Qt
            self.skipTest("Qt unavailable: %s" % exc)
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.assertIsNotNone(app)
        tmp = Path(tempfile.mkdtemp(prefix="t226-widget-"))
        try:
            shutil.copytree(FIXTURE, tmp / "study")
            workdir = tmp / "run"
            workdir.mkdir()
            sleeper = subprocess.Popen([sys.executable, "-c",
                                        "import time; time.sleep(60)"])
            payload = {"state": "running", "phase": "doe", "done": 37, "total": 96,
                       "progress": {"phase": "doe", "total": 96, "done": 35,
                                    "failed": 2, "running": 3, "workers": 3,
                                    "eta_s": 1440.0, "eta_basis": "measured",
                                    "median_s": 41, "eta_samples": 10,
                                    "overall": 0.35}}
            widget = run_widget.Run.create(
                None, tmp / "study" / "study.json", workdir,
                status_fn=lambda *a, **k: payload,
                launcher=lambda *a, **k: (sleeper.pid, ["stub"]),
                opener=lambda path: True)
            try:
                widget.watch_timer.stop()
                widget.pid = sleeper.pid
                widget.active_stage = "optimize"
                widget.state = "running"
                widget.started_epoch = time.time()
                widget.poll()
                self.assertFalse(widget.doe_label.isHidden())
                self.assertIn("DOE 37/96", widget.doe_label.text())
                self.assertIn("~24 min left", widget.doe_label.text())
                self.assertEqual(widget.progress.value(), 35)
                self.assertIn("Time remaining", widget.eta_label.toolTip())
            finally:
                widget.timer.stop()
                widget.watch_timer.stop()
                sleeper.kill()
                sleeper.wait()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
