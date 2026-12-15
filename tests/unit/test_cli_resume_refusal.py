"""T-225 (G-105..G-107) CLI side: --resume clears the stop flag only when the
stage starts, refusals write an explicit exit record, the per-sample timeout
precedence (--timeout > study.solver.timeout_s > 1800 s) is recorded, the
timeout clock is monotonic, and an optimize --resume keeps finished samples.
"""

import contextlib
import io
import json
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
from OptiFEM.core import mesh_settings, runner, study_db  # noqa: E402
from runner.childcmd import python_child  # noqa: E402
from tests.envguard import fake_meminfo  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "study_small"
STUB = ROOT / "tools" / "stub_variant.py"


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t225-cli-"))
        shutil.copytree(FIXTURE, self.tmp / "study")
        self.study_path = self.tmp / "study" / "study.json"
        self.workdir = self.tmp / "run"
        mesh_settings.clear_override()

    def tearDown(self):
        mesh_settings.clear_override()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_study(self, **changes):
        study = json.loads(self.study_path.read_text())
        for key, value in changes.items():
            if value is None:
                study.pop(key, None)
            else:
                study[key] = value
        self.study_path.write_text(json.dumps(study, indent=2))

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(run_study.runner, "cli_path", return_value="freecadcmd"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run_study.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def batch(self, *extra):
        return self.main("--study", str(self.study_path), "--samples", "2",
                         "--workers", "1", "--workdir", str(self.workdir),
                         "--stub-script", str(STUB), *extra)

    def exit_record(self):
        path = self.workdir / "campaign" / "exit.json"
        return json.loads(path.read_text()) if path.is_file() else None


class TestStopFlagOnResume(CliCase):
    def test_resume_clears_the_stop_flag_at_start(self):
        flag = runner.write_stop_flag(self.workdir)
        # A flag older than the run: the resumed campaign must not stop on it.
        old = json.loads(flag.read_text())
        old["epoch"] = time.time() - 60
        flag.write_text(json.dumps(old))
        code, _out, err = self.batch("--resume")
        self.assertEqual(code, 0, err[-2000:])
        self.assertFalse(flag.exists(), "the resumed stage started: flag cleared")
        summary = json.loads((self.workdir / "summary.json").read_text())
        self.assertEqual(summary["completed"], 2)

    def test_refused_stage_keeps_the_stop_flag(self):
        flag = runner.write_stop_flag(self.workdir)
        with mock.patch.object(run_study, "_sampled_parameter_check",
                               return_value="no sampled parameters"):
            code, _out, _err = self.batch("--resume")
        self.assertEqual(code, 2)
        self.assertTrue(flag.is_file(), "a refusal never starts: flag stays")
        record = self.exit_record()
        self.assertEqual(record["state"], "refused")
        self.assertEqual(record["stage"], "campaign")
        self.assertEqual(record["code"], "X003")
        self.assertIn("no sampled parameters", record["reason"])

    def test_memory_refusal_is_recorded_as_refused(self):
        def refuse(*_a, **_k):
            raise runner.RunnerMemoryError(
                "memory: mesh 1 mm needs ~40 GB for one run; 6 GB available")
        with mock.patch.object(run_study.runner, "run_batch", side_effect=refuse):
            code, _out, _err = self.batch()
        self.assertEqual(code, 2)
        record = self.exit_record()
        self.assertEqual((record["state"], record["code"]), ("refused", "X001"))
        payload = run_study._status_payload(self.workdir.resolve())
        self.assertEqual(payload["exit_state"], "refused")
        self.assertIn("needs ~40 GB", payload["reason"])

    def test_lock_refusal_is_recorded(self):
        self.workdir.mkdir(parents=True)
        (self.workdir / "campaign").mkdir()
        (self.workdir / "campaign" / "lock.json").write_text(json.dumps(
            {"pid": 999999999, "token": "x"}))
        with self.assertRaises(SystemExit):
            self.batch()
        record = self.exit_record()
        self.assertEqual((record["state"], record["code"]), ("refused", "X004"))


class TestPilotStopFlags(CliCase):
    def test_pilot_resume_clears_its_own_and_the_workdir_flag(self):
        pilot = self.workdir / "pilot-20261111-000000-abcd"
        own = runner.write_stop_flag(pilot)
        parent = runner.write_stop_flag(self.workdir)
        cleared = runner.clear_stop_flags(pilot)
        self.assertEqual(sorted(cleared), sorted([str(own), str(parent)]))
        self.assertFalse(own.exists() or parent.exists())

    def test_a_workdir_launch_leaves_parent_flags_alone(self):
        parent = runner.write_stop_flag(self.tmp)
        runner.write_stop_flag(self.workdir)
        runner.clear_stop_flags(self.workdir)
        self.assertTrue(parent.is_file())
        parent.unlink()

    def test_quick_resume_of_a_stopped_pilot_runs_the_rest(self):
        """Smoke finding: the workdir flag written by the same Stop, seconds
        earlier, made the resumed pilot stop at once."""
        pilot = self.workdir / "pilot-20261111-000000-abcd"
        self.workdir = pilot
        runner.write_stop_flag(pilot.parent)
        runner.write_stop_flag(pilot)
        code, _out, err = self.batch("--resume")
        self.assertEqual(code, 0, err[-2000:])
        summary = json.loads((pilot / "summary.json").read_text())
        self.assertFalse(summary["stopped"])
        self.assertEqual(summary["completed"], 2)

    def test_stopped_campaign_writes_a_stopped_record(self):
        summary = {"stopped": True, "completed": 1, "pending": 3, "failed": 0,
                   "skipped": 0, "workers": 1, "wall_time": 1.0}
        with mock.patch.object(run_study.runner, "run_batch", return_value=summary), \
                mock.patch.object(run_study, "_record_run_mesh"):
            code, _out, _err = self.batch()
        self.assertEqual(code, 0)
        record = self.exit_record()
        self.assertEqual((record["state"], record["stage"]), ("stopped", "campaign"))
        self.assertIn("3 pending", record["reason"])


class TestReportRefusal(CliCase):
    def test_stale_mesh_report_writes_a_refused_record(self):
        self.set_study(mesh={"size": 3, "order": 1})
        self.workdir.mkdir(parents=True)
        (self.workdir / "optimization.json").write_text(json.dumps(
            {"status": "passed", "mesh": {"size": 8, "order": 1}}))
        flag = runner.write_stop_flag(self.workdir)
        code, _out, err = self.main("--study", str(self.study_path),
                                    "--workdir", str(self.workdir), "--report",
                                    "--resume")
        self.assertEqual(code, 2)
        self.assertIn("report refused", err)
        record = self.exit_record()
        self.assertEqual(record["state"], "refused")
        self.assertEqual(record["stage"], "report")
        self.assertEqual(record["code"], "X002")
        self.assertIn("8 mm", record["reason"])
        self.assertTrue(flag.is_file(), "a refused report leaves the stop flag")


class TestTimeoutPrecedence(CliCase):
    def test_effective_timeout_order(self):
        self.assertEqual(runner.effective_timeout({"solver": {"timeout_s": 600}}, 90),
                         (90, "cli"))
        self.assertEqual(runner.effective_timeout({"solver": {"timeout_s": 600}}, None),
                         (600, "study"))
        self.assertEqual(runner.effective_timeout({"solver": {}}, None),
                         (1800, "default"))
        self.assertEqual(runner.effective_timeout(None, 0), (1800, "default"))

    def run_and_read(self, *extra):
        code, _out, err = self.batch(*extra)
        self.assertEqual(code, 0, err[-2000:])
        summary = json.loads((self.workdir / "summary.json").read_text())
        stage = json.loads((self.workdir / "campaign" / "stage.json").read_text())
        shutil.rmtree(self.workdir)
        return summary, stage, err

    def test_flag_wins_and_is_recorded(self):
        self.set_study(solver={"timeout_s": 600})
        summary, stage, err = self.run_and_read("--timeout", "77")
        self.assertEqual((summary["timeout_s"], summary["timeout_source"]), (77, "cli"))
        self.assertEqual((stage["timeout_s"], stage["timeout_source"]), (77, "cli"))
        self.assertIn("timeout per sample 77 s (source: cli)", err)

    def test_study_then_default(self):
        self.set_study(solver={"timeout_s": 600})
        summary, stage, _err = self.run_and_read()
        self.assertEqual((summary["timeout_s"], summary["timeout_source"]),
                         (600, "study"))
        self.set_study(solver={})
        summary, stage, _err = self.run_and_read()
        self.assertEqual((summary["timeout_s"], summary["timeout_source"]),
                         (1800, "default"))
        self.assertEqual(stage["timeout_source"], "default")

    def test_optimize_records_the_timeout(self):
        seen = {}

        def fake_optimize(*args, **kwargs):
            seen.update(kwargs)
            return 0
        with mock.patch.object(run_study, "optimize_study", side_effect=fake_optimize):
            code, _out, _err = self.main("--study", str(self.study_path), "--workdir",
                                         str(self.workdir), "--optimize",
                                         "--timeout", "120", "--resume")
        self.assertEqual(code, 0)
        self.assertEqual(seen["timeout"], 120)
        self.assertTrue(seen["resume"])
        stage = json.loads((self.workdir / "campaign" / "stage.json").read_text())
        self.assertEqual((stage["stage"], stage["timeout_s"], stage["timeout_source"]),
                         ("optimize", 120, "cli"))
        self.assertTrue(stage["resume"])

    def test_optimize_refusal_writes_a_record(self):
        def refuse(*_a, **_k):
            raise SystemExit("optimize: cannot start: memory: verify mesh needs "
                             "~9 GB for one run")
        with mock.patch.object(run_study, "optimize_study", side_effect=refuse):
            with self.assertRaises(SystemExit):
                self.main("--study", str(self.study_path), "--workdir",
                          str(self.workdir), "--optimize")
        record = self.exit_record()
        self.assertEqual((record["state"], record["stage"], record["code"]),
                         ("refused", "optimize", "X001"))


SLEEPER = """import sys, time
time.sleep(float(sys.argv[2]) if len(sys.argv) > 2 else 0.5)
"""


class TestMonotonicTimeout(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t225-mono-"))
        self.script = self.tmp / "sleeper.py"
        self.script.write_text(SLEEPER)
        self.job = self.tmp / "variant" / "job.json"
        self.job.parent.mkdir()
        self.job.write_text("{}")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_subprocess_wait_uses_the_monotonic_clock(self):
        clock = getattr(subprocess, "_time", None)
        if clock is None:
            self.skipTest("subprocess._time not present in this Python")
        self.assertIs(clock, time.monotonic)

    def test_wall_clock_jumps_never_fire_the_timeout(self):
        """A suspend/resume or NTP jump moves time.time(), not monotonic."""
        real = time.time
        jumps = {"n": 0}

        def jumping():
            jumps["n"] += 1
            return real() + 86400.0 * jumps["n"]
        command = python_child(self.script) + []
        with mock.patch("time.time", side_effect=jumping):
            outcome = runner._run_one(command + [], self.job, self.job.parent, 30,
                                      stub=True, registry=self.tmp)
        self.assertFalse(outcome["timed_out"])
        self.assertEqual(outcome["returncode"], 0)

    def test_monotonic_timeout_still_fires(self):
        slow = self.tmp / "slow.py"
        slow.write_text("import time\ntime.sleep(30)\n")
        started = time.monotonic()
        outcome = runner._run_one(python_child(slow), self.job, self.job.parent, 1,
                                  stub=True, registry=self.tmp)
        self.assertTrue(outcome["timed_out"])
        self.assertLess(time.monotonic() - started, 20)


class TestOptimizeResumeKeepsFinished(CliCase):
    def test_done_rows_are_kept_and_pending_rerun(self):
        study = json.loads(self.study_path.read_text())
        doe = self.workdir / "doe"
        store = study_db.RunStore(doe / "study.db")
        values = [{"Length": 16.0 + i, "Width": 17.0} for i in range(4)]
        hashes = [study_db.canonical_hash(v) for v in values]
        # T-233: the rows were written by a run with the same result
        # signature (mesh and study inputs); unsigned rows are re-run.
        from OptiFEM.core import result_signature
        signature = result_signature.for_study(
            study, run_study._base_document(study, self.study_path))["signature"]
        for v in values:
            store.enqueue(v, signature=signature)
        # 0: done (ok result), 1: failed with a result, 2: failed without a
        # result (interrupted), 3: pending.
        for index, status in ((0, "done"), (1, "failed"), (2, "failed")):
            row = store.get(hashes[index])
            run = doe / "variants" / hashes[index][:16] / "run"
            if index in (0, 1):
                run.mkdir(parents=True)
                (run / "result.json").write_text(json.dumps(
                    {"status": "ok" if index == 0 else "failed"}))
            store.finish(row["run_id"], status, None if index == 0 else "S003",
                         None, 1.0)
        store.close()
        launched = []

        def fake_run_one(command, job_path, variant_dir, timeout, guard=None,
                         registry=None, stub=False):
            launched.append((Path(variant_dir).name, timeout))
            out = Path(variant_dir) / "run" / "result.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"status": "ok"}))
            return {"returncode": 0, "timed_out": False, "wall_time": 0.1,
                    "peak_rss": 0, "log": "", "oom": False}
        # _run_fea imports OptiFEM.core.runner at call time; another test may
        # have re-imported it, so patch the module it will actually get.
        import importlib
        core_runner = importlib.import_module("OptiFEM.core.runner")
        saved = dict(run_study._MEMORY)
        run_study._MEMORY.update({"resume": True, "timeout_s": 123,
                                  "started": time.time(), "root": str(self.workdir)})
        try:
            with fake_meminfo(), \
                    mock.patch.object(core_runner, "_run_one", side_effect=fake_run_one), \
                    mock.patch.object(core_runner, "cli_command", return_value=["x"]), \
                    mock.patch.object(core_runner, "cli_path", return_value="x"):
                records = run_study._run_fea(study, self.study_path, values, doe, 2)
        finally:
            run_study._MEMORY.clear()
            run_study._MEMORY.update(saved)
        self.assertEqual(sorted(name for name, _t in launched),
                         sorted([hashes[2][:16], hashes[3][:16]]))
        self.assertEqual({t for _n, t in launched}, {123})
        by_hash = {r["param_hash"]: r for r in records}
        self.assertTrue(by_hash[hashes[0]]["ok"] and by_hash[hashes[0]]["kept"])
        self.assertFalse(by_hash[hashes[1]]["ok"])
        self.assertTrue(by_hash[hashes[1]]["kept"])
        store = study_db.RunStore(doe / "study.db")
        counts = store.counts()
        store.close()
        self.assertEqual(counts["done"], 3)
        self.assertEqual(counts["failed"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
