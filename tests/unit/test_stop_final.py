"""T-223 (G-102): Stop is final.

- CLI _stop kills every recorded worker group (own session, cwd outside the
  workdir) and their own-session children (like ccx), then confirms none
  remain;
- the stop flag stops the campaign loop before the next sample;
- GUI model: Stop during a chain pilot clears the chain, stops run_dir and
  workdir, and no next stage is ever launched (even with a poll in flight).
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import mesh_advisor, runner, study_db  # noqa: E402
from runner.childcmd import python_child  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "study_small"

WORKER = """import json, os, subprocess, sys, time
job = sys.argv[1]
# A solver-like child in its own session, cwd outside the workdir.
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                         start_new_session=True, cwd=os.path.dirname(%(out)r))
open(os.path.join(%(out)r, "child-%%d.pid" %% os.getpid()), "w").write(str(child.pid))
time.sleep(120)
"""

STUB = """import json, os, sys, time
from pathlib import Path
counter = Path(os.environ["T223_COUNTER"])
counter.write_text(str(int(counter.read_text() or 0) + 1) if counter.exists() else "1")
time.sleep(float(os.environ.get("T223_SLEEP", "1.0")))
job_path = Path(sys.argv[1]).resolve()
out = job_path.parent / "run" / "result.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({"status": "ok", "results": {"max_stress_mpa": 1.0,
                           "max_displacement_mm": 1e-5}}) + "\\n")
"""


def _alive(pid):
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    try:
        state = Path("/proc/%d/stat" % int(pid)).read_text().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except (OSError, IndexError):
        return True


class TestCliStop(unittest.TestCase):
    def setUp(self):
        from OptiFEM.cli import run_study
        self.run_study = run_study
        self.tmp = Path(tempfile.mkdtemp(prefix="t223-stop-"))
        self.workdir = self.tmp / "work"
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        for path in self.outside.glob("child-*.pid"):
            try:
                os.kill(int(path.read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def spawn_worker(self, name):
        job = self.workdir / "variants" / name / "job.json"
        job.parent.mkdir(parents=True)
        job.write_text("{}")
        script = self.outside / "worker.py"
        script.write_text(WORKER % {"out": str(self.outside)})
        proc = subprocess.Popen(python_child(script, job), cwd=str(self.outside),
                                start_new_session=True)
        self.procs.append(proc)
        runner.register_worker(self.workdir, proc.pid, job)
        return proc

    def child_pids(self, count):
        deadline = time.time() + 60
        while time.time() < deadline:
            found = list(self.outside.glob("child-*.pid"))
            if len(found) >= count and all(path.read_text() for path in found):
                return [int(path.read_text()) for path in found]
            time.sleep(0.05)
        self.fail("worker children did not start")

    def test_recorded_workers_and_their_children_are_killed(self):
        workers = [self.spawn_worker("a"), self.spawn_worker("b")]
        children = self.child_pids(2)
        for proc in workers:
            self.assertNotEqual(os.getpgid(proc.pid), os.getpgid(0))
            self.assertFalse(os.readlink("/proc/%d/cwd" % proc.pid).startswith(
                str(self.workdir)))
        outcome = self.run_study._stop(self.workdir, grace=1.0, rescan=1.0)
        for proc in workers:
            proc.wait(timeout=10)
        deadline = time.time() + 5
        while time.time() < deadline and any(_alive(pid) for pid in children):
            time.sleep(0.05)
        for pid in [proc.pid for proc in workers] + children:
            self.assertFalse(_alive(pid), pid)
        self.assertEqual(outcome["remaining"], [])
        for pid in [proc.pid for proc in workers] + children:
            self.assertIn(pid, outcome["killed"])
        self.assertTrue(Path(outcome["stop_flag"]).is_file())

    def test_campaign_named_only_inside_quoted_argv_is_killed(self):
        """The launcher passes argv as JSON inside FreeCADCmd -c: the workdir
        is followed by a quote, not a separator (smoke finding)."""
        self.workdir.mkdir(parents=True)
        code = "import time; argv = ['--workdir', %r]; time.sleep(60)" % str(self.workdir)
        campaign = subprocess.Popen([sys.executable, "-c", code], cwd=str(self.outside),
                                    start_new_session=True)
        self.procs.append(campaign)
        (self.workdir / "run_ui.json").write_text(json.dumps({"pid": campaign.pid}))
        sibling = Path(str(self.workdir) + "-test")
        sibling.mkdir()
        code2 = "import time; argv = ['--workdir', %r]; time.sleep(60)" % str(sibling)
        other = subprocess.Popen([sys.executable, "-c", code2], cwd=str(self.outside),
                                 start_new_session=True)
        self.procs.append(other)
        outcome = self.run_study._stop(self.workdir, grace=1.0, rescan=0.5)
        campaign.wait(timeout=10)
        self.assertIn(campaign.pid, outcome["killed"])
        self.assertTrue(_alive(other.pid), "a sibling workdir must not match")

    def test_unrelated_process_with_a_recycled_pid_is_left_alone(self):
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 cwd=str(self.outside), start_new_session=True)
        self.procs.append(other)
        # A stale workers.jsonl entry naming a pid that is not ours any more.
        job = self.workdir / "variants" / "old" / "job.json"
        job.parent.mkdir(parents=True)
        runner.register_worker(self.workdir, other.pid, job)
        outcome = self.run_study._stop(self.workdir, grace=0.5, rescan=0.5)
        self.assertTrue(_alive(other.pid))
        self.assertNotIn(other.pid, outcome["killed"])

    def test_status_reports_stopped(self):
        self.workdir.mkdir(parents=True)
        self.run_study._stop(self.workdir, grace=0.1, rescan=0.1)
        payload = self.run_study._status_payload(self.workdir)
        self.assertEqual(payload["state"], "stopped")


class TestStopFlagLoop(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t223-flag-"))
        self.study = self.tmp / "study_small"
        shutil.copytree(FIXTURE, self.study)
        self.workdir = self.tmp / "run"
        self.counter = self.tmp / "counter.txt"
        self.stub = self.tmp / "stub.py"
        self.stub.write_text(STUB)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stop_flag_prevents_another_sample(self):
        backup = dict(os.environ)
        os.environ.update({"T223_COUNTER": str(self.counter), "T223_SLEEP": "1.5"})

        def press_stop():
            deadline = time.time() + 20
            while time.time() < deadline and not runner.read_workers(self.workdir):
                time.sleep(0.05)
            runner.write_stop_flag(self.workdir)

        thread = threading.Thread(target=press_stop, daemon=True)
        thread.start()
        try:
            summary = runner.run_batch(
                self.study / "study.json", samples=4, workers=1, seed=0,
                workdir=self.workdir, command=python_child(self.stub), stub=True,
                timeout=30, retries=0)
        finally:
            os.environ.clear()
            os.environ.update(backup)
        thread.join(timeout=5)
        self.assertEqual(int(self.counter.read_text()), 1)
        self.assertTrue(summary["stopped"])
        self.assertEqual(summary["completed"], 1)
        self.assertEqual(summary["pending"], 3)

    def test_older_flag_is_ignored_by_a_new_campaign(self):
        runner.write_stop_flag(self.workdir)
        guard = runner.CampaignGuard(self.workdir, started=time.time() + 5)
        self.assertFalse(guard.stopped())
        self.assertTrue(runner.stop_requested(self.workdir / "doe" / "variants" / "x",
                                              since=0))


def _qt_available():
    try:
        import PySide6  # noqa: F401
        return True
    except Exception:
        try:
            import PySide2  # noqa: F401
            return True
        except Exception:
            return False


class GuiBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        from tests.unit.test_run_tab import study as make_study, write_study
        from OptiFEM.gui import run_widget
        self.tmp = Path(tempfile.mkdtemp(prefix="t223-gui-"))
        (self.tmp / "materials.csv").write_text(
            "# optifem-units: stress=MPa density=kg/m3\n"
            "name,E,nu,density,yield\nSteel,210000,0.3,7850,250\n")
        self.path = write_study(self.tmp, make_study())
        self.workdir = self.tmp / "run"
        self.workdir.mkdir()
        self.launches = []
        self.stops = []
        self.procs = []

        def launcher(study_path, workdir, args, runner=None):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                    start_new_session=True)
            self.procs.append(proc)
            self.launches.append((str(workdir), list(args)))
            return proc.pid, ["stub"]

        def stopper(directory, runner=None):
            self.stops.append(str(directory))
            for proc in self.procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            return True, "stopped campaign; killed pids []; remaining none"

        self.widget = run_widget.Run.create(
            None, self.path, self.workdir,
            status_fn=lambda *a, **k: {"state": "running", "phase": "preflight",
                                       "done": 0, "total": 1, "alive": True},
            launcher=launcher, stopper=stopper,
            memory_info=lambda: {"total": 64 * 1024 ** 3, "available": 48 * 1024 ** 3},
            opener=lambda path: True)
        self.widget.watch_timer.stop()

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        try:
            self.widget.timer.stop()
            self.widget.watch_timer.stop()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start_chain(self):
        self.widget.chain_check.setChecked(True)
        self.widget.start()
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.widget.chain_stage, "pilot")
        self.widget.poll()  # pilot running
        self.assertEqual(len(self.launches), 1)



@unittest.skipUnless(_qt_available(), "PySide not available")
class TestGuiStop(GuiBase):
    def test_stop_during_pilot_is_final(self):
        self.start_chain()
        run_dir = Path(self.widget.run_dir)
        self.assertTrue(run_dir.name.startswith("pilot-"))
        self.widget.stop()
        # run_dir AND workdir were stopped.
        self.assertEqual(self.stops, [str(run_dir), str(self.workdir)])
        self.assertIsNone(self.widget.chain)
        self.assertIsNone(self.widget.chain_stage)
        self.assertEqual(self.widget.chain_index, -1)
        self.assertEqual(self.widget.chain_results[-1][:2], ("pilot", "stopped"))
        self.assertFalse(self.widget.timer.isActive())
        for _ in range(5):
            view = self.widget.poll()
        self.assertEqual(view["state"], "stopped")
        self.assertTrue(view["final"])
        self.assertEqual(len(self.launches), 1, "no further stage may launch")
        text = self.widget.status_label.text()
        self.assertIn("Stopped by user: pilot", text)
        self.assertIn("no further stages will run", text)
        self.assertRegex(text, r"\d+ done / \d+ total")

    def test_poll_in_flight_cannot_advance(self):
        self.start_chain()
        view = {"state": "completed", "done": 1, "total": 1, "failed": 0,
                "final": True}
        self.widget.stop()
        self.assertIsNone(self.widget._advance_chain(view))
        self.assertIsNone(self.widget._launch_next_stage())
        self.assertEqual(len(self.launches), 1)

    def test_timer_keeps_polling_until_nothing_is_alive(self):
        self.start_chain()
        self.widget.stopper = lambda directory, runner=None: (True, "slow stop")
        self.widget.timer.start()
        self.widget.stop()
        self.assertEqual(self.widget.state, "stopping")
        self.assertTrue(self.widget.timer.isActive())
        for proc in self.procs:
            proc.kill()
            proc.wait(timeout=5)
        view = self.widget.poll()
        self.assertTrue(view["final"])
        self.assertFalse(self.widget.timer.isActive())
        self.assertEqual(len(self.launches), 1)

    def test_start_after_stop_is_explicit(self):
        self.start_chain()
        self.widget.stop()
        self.widget.start()
        self.assertEqual(len(self.launches), 2)
        self.assertFalse(self.widget.user_stopped)


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestGuiMemoryGate(GuiBase):
    def calibrate(self):
        """A done pilot row: 4000 elements at 8 mm, V = 300000 mm3."""
        pilot = self.workdir / "pilot-old"
        store = study_db.RunStore(pilot / "study.db")
        values = {"x": 1.0}
        store.enqueue(values)
        row = store.get(study_db.canonical_hash(values))
        variant = pilot / "variants" / row["param_hash"][:16]
        (variant / "run").mkdir(parents=True)
        (variant / "job.json").write_text(json.dumps({"mesh": {"size": 8.0, "order": 1}}))
        (variant / "run" / "result.json").write_text(json.dumps(
            {"status": "ok", "mesh": {"elements": 4000, "mesh_order": 1},
             "results": {"mass_cad_volumes_mm3": {"A": 300000.0}}}))
        store.finish(row["run_id"], "done", wall_time=4.0,
                     result_path=str(variant / "run" / "result.json"))
        store.close()
        # T-232: the synthetic calibration's V = 300000 mm3 is not the
        # fixture model's; keep the design-volume source out of these gate
        # tests (test_design_volume_guard covers the largest-design rule).
        self.widget.mesh_volumes = lambda study, path: None
        self.widget._mesh_volumes_key = None

    def set_mesh(self, size):
        study = json.loads(self.path.read_text())
        study["mesh"] = {"size": size, "order": 1}
        self.path.write_text(json.dumps(study, indent=2))
        self.widget.refresh_from_disk(force=True)

    def test_campaign_workers_reduced_and_said(self):
        self.calibrate()
        self.set_mesh(2.5)
        k = 4000 * 8.0 ** 3 / 300000.0
        # T-231: the default order-1 cost is 20 KB/element (16 measured x
        # 1.25), for the study's own contact flag.
        study = json.loads(self.path.read_text())
        bpe = mesh_advisor.default_bytes_per_element(
            1, mesh_advisor.has_contacts(study))
        per_run = 350 * 1024 ** 2 + (k * 300000 / 2.5 ** 3) * bpe
        self.widget.memory_info = lambda: {
            "total": 15 * 1024 ** 3,
            "available": int(2 * per_run + 2.25 * 1024 ** 3 + 1e6)}
        self.widget.pilot_cache = None
        self.widget.chain_check.setChecked(False)
        self.widget.mode_buttons["pilot"].setChecked(True)
        allowed, settings = self.widget._memory_gate(
            "campaign", dict(self.widget.settings(), workers=4))
        self.assertTrue(allowed)
        self.assertEqual(settings["workers"], 2)
        self.assertIn("workers reduced 4 -> 2", self.widget.memory_note)

    def test_refused_when_one_run_does_not_fit(self):
        self.calibrate()
        self.set_mesh(2.5)
        self.widget.memory_info = lambda: {"total": 15 * 1024 ** 3,
                                           "available": 3 * 1024 ** 3}
        self.widget.chain_check.setChecked(True)
        self.widget.start()
        self.assertEqual(self.launches, [])
        text = self.widget.status_label.text()
        self.assertIn("Start refused (memory)", text)
        self.assertIn("mesh 2.5 mm needs", text)
        self.assertIn("try >=", text)
        self.assertIsNone(self.widget.chain)


if __name__ == "__main__":
    unittest.main(verbosity=2)
