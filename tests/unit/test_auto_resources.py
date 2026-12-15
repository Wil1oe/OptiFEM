"""T-239 follow-up: automatic workers (memory guard numbers) and threads
(cores - 2 split over the workers), per phase and after the memory probe.
Fakes only: no FreeCAD, no solve."""

import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import importlib  # noqa: E402

from OptiFEM.core import mesh_advisor  # noqa: E402


def mods():
    """The modules as sys.modules holds them now (other tests reload some)."""
    return (importlib.import_module("OptiFEM.cli.run_study"),
            importlib.import_module("OptiFEM.core.hardware"),
            importlib.import_module("OptiFEM.core.offload"),
            importlib.import_module("OptiFEM.core.runner"))
from tests.unit.test_offload import SETTINGS, copy_study  # noqa: E402

GB = 1024 ** 3


def job_for(study, stages=("pilot", "optimize"), resources=None):
    offload = importlib.import_module("OptiFEM.core.offload")
    job = {"stages": offload.stage_plan(list(stages), SETTINGS, "t"),
           "resources": resources or {"workers": "auto", "threads_per_worker": "auto"}}
    return job


class PlanCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t239-auto-"))
        self.study = copy_study(self.tmp / "study")
        self.volumes = importlib.import_module("OptiFEM.core.mesh_advisor").volume_basis(
            200000.0, [{"values": {}, "volume_mm3": 600000.0, "hash": "h"}],
            source="parameter-range corners")

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def plan(self, per_run, total, available, cores=12, resources=None,
             stages=("pilot", "optimize")):
        _rs, _hw, offload, _rn = mods()
        with mock.patch("OptiFEM.core.mesh_advisor.memory_per_run",
                        return_value=(int(per_run), "fake basis")):
            return offload.resource_plan(job_for(self.study, stages, resources),
                                         self.study, cores=cores,
                                         info={"total": int(total),
                                               "available": int(available)},
                                         volumes=self.volumes)

    def phase(self, payload, name):
        return next(item for item in payload["stages"] if item["phase"] == name)


class TestAutoPlan(PlanCase):
    def test_a_12_cores_16_gb_1_9_gb_per_run(self):
        run_study, hardware, offload, runner = mods()
        payload = self.plan(1.9 * GB, 16 * GB, 16 * GB)
        doe = self.phase(payload, "optimize DOE/infill")
        # reserve = max(2 GB, 15 % of 16 GB) = 2.4 GB; budget 13.6 GB;
        # floor(13.6 / 1.9) = 7 <= cores - 2 = 10; threads floor(10 / 7) = 1.
        self.assertAlmostEqual(payload["budget_bytes"] / GB, 13.6, places=6)
        self.assertEqual((doe["workers"], doe["threads"]), (7, 1))
        self.assertEqual(doe["line"].split(" (")[0], "resources: 7 workers × 1 thread")
        self.assertIn("memory: 1.9 GB/run, 13.6 GB budget; cores 12 − 2", doe["line"])
        pilot = self.phase(payload, "pilot")
        self.assertEqual((pilot["workers"], pilot["threads"]), (1, 10))

    def test_b_memory_limited_gives_fewer_workers_more_threads(self):
        run_study, hardware, offload, runner = mods()
        payload = self.plan(1.9 * GB, 16 * GB, 8 * GB)
        doe = self.phase(payload, "optimize DOE/infill")
        # budget 8 - 2.4 = 5.6 GB -> 2 workers -> floor(10 / 2) = 5 threads
        self.assertEqual((doe["workers"], doe["threads"]), (2, 5))

    def test_capped_at_cores_minus_2_and_refused_when_one_does_not_fit(self):
        run_study, hardware, offload, runner = mods()
        payload = self.plan(0.1 * GB, 64 * GB, 64 * GB)
        doe = self.phase(payload, "optimize DOE/infill")
        self.assertEqual((doe["workers"], doe["threads"]), (10, 1))
        refused = self.plan(9 * GB, 16 * GB, 8 * GB)
        self.assertTrue(self.phase(refused, "optimize DOE/infill")["refuse"])
        self.assertIn("refused", self.phase(refused, "optimize DOE/infill")["line"])

    def test_c_cgroup_cpu_quota(self):
        run_study, hardware, offload, runner = mods()
        with mock.patch.object(hardware, "cgroup_cpu_limit", return_value=4.0), \
                mock.patch("os.sched_getaffinity", return_value=set(range(12))):
            cores = hardware.usable_cores()
        self.assertEqual(cores, 4)
        payload = self.plan(0.5 * GB, 16 * GB, 16 * GB, cores=cores)
        doe = self.phase(payload, "optimize DOE/infill")
        self.assertEqual((doe["workers"], doe["threads"]), (2, 1))
        self.assertEqual(self.phase(payload, "pilot")["threads"], 2)

    def test_e_explicit_values_win(self):
        run_study, hardware, offload, runner = mods()
        payload = self.plan(0.5 * GB, 16 * GB, 16 * GB,
                            resources={"workers": 3, "threads_per_worker": 2})
        doe = self.phase(payload, "optimize DOE/infill")
        self.assertEqual((doe["workers"], doe["threads"]), (3, 2))
        lowered = self.plan(4 * GB, 16 * GB, 12 * GB,
                            resources={"workers": 3, "threads_per_worker": 2})
        self.assertEqual(self.phase(lowered, "optimize DOE/infill")["workers"], 2)
        self.assertEqual(offload.resolve_resources({"workers": 3, "threads_per_worker": 2},
                                                   12), (3, 2))

    def test_f_never_above_cores_minus_2(self):
        run_study, hardware, offload, runner = mods()
        for cores in (1, 2, 3, 4, 6, 12, 32):
            for per_run in (0.05, 0.4, 1.9, 5.0):
                for available in (4, 16, 64):
                    payload = self.plan(per_run * GB, 64 * GB, available * GB,
                                        cores=cores)
                    for item in payload["stages"]:
                        if item["refuse"] or item.get("skipped"):
                            # T-250: a verify that does not fit is skipped.
                            continue
                        self.assertLessEqual(item["workers"] * item["threads"],
                                             max(1, cores - 2),
                                             (cores, per_run, available, item))
                        self.assertGreaterEqual(item["threads"], 1)

    def test_launch_threads(self):
        run_study, hardware, offload, runner = mods()
        launch = hardware.LaunchThreads(samples=6, cores=12)
        self.assertEqual(launch.for_launch(1), (10, True))     # the probe alone
        self.assertEqual(launch.for_launch(3), (3, True))      # after the probe
        self.assertEqual(launch.for_launch(3), (3, False))
        single = hardware.LaunchThreads(samples=1, cores=12)
        self.assertEqual(single.for_launch(4)[0], 10)          # one verify run

    def test_resources_text(self):
        run_study, hardware, offload, runner = mods()
        self.assertEqual(hardware.resources_text(6, 1, 1.9 * GB, 12.4 * GB, 12),
                         "resources: 6 workers × 1 thread (memory: 1.9 GB/run, "
                         "12.4 GB budget; cores 12 − 2)")


class TestCliAuto(unittest.TestCase):
    def setUp(self):
        run_study = mods()[0]
        self.saved = dict(run_study._AUTO)

    def tearDown(self):
        run_study = mods()[0]
        run_study._AUTO.clear()
        run_study._AUTO.update(self.saved)

    def args(self, **kwargs):  # noqa: D401
        base = dict(workers=None, optimize_workers=3, threads_per_worker=1,
                    converge=False)
        base.update(kwargs)
        return type("Args", (), base)()

    def test_auto_args(self):
        run_study, hardware, offload, runner = mods()
        with mock.patch.object(hardware, "total_cores", return_value=12):
            args = run_study._resolve_auto_args(self.args(
                optimize_workers="auto", threads_per_worker="auto"))
            self.assertEqual((args.optimize_workers, args.threads_per_worker), (10, 1))
            self.assertTrue(run_study._AUTO["threads"])
            args = run_study._resolve_auto_args(self.args(workers="auto", converge=True))
            self.assertEqual(args.workers, 2)
            args = run_study._resolve_auto_args(self.args(optimize_workers=4,
                                                          threads_per_worker=2))
            self.assertEqual((args.optimize_workers, args.threads_per_worker), (4, 2))
            self.assertFalse(run_study._AUTO["threads"])

    def test_parser_accepts_auto(self):
        run_study, hardware, offload, runner = mods()
        self.assertEqual(run_study._int_or_auto("AUTO"), "auto")
        self.assertEqual(run_study._int_or_auto("3"), 3)


class TestRecalibration(unittest.TestCase):
    """(d) the probe changes the workers: later samples get the new threads."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t239-probe-"))
        study = copy_study(self.tmp / "study")
        run_study = mods()[0]
        self.study_path = study
        self.study = run_study._study_load(study)
        self.saved = (dict(run_study._MEMORY), dict(run_study._AUTO))
        self.lock = threading.Lock()
        self.running = 0
        self.peak_threads = 0
        self.launched = []
        self.current = 0

    def tearDown(self):
        run_study = mods()[0]
        run_study._MEMORY.clear(); run_study._MEMORY.update(self.saved[0])
        run_study._AUTO.clear(); run_study._AUTO.update(self.saved[1])
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def fake_run_one(self, command, job_path, variant_dir, timeout, **_kwargs):
        threads = json.loads(Path(job_path).read_text())["threads_per_worker"]
        with self.lock:
            self.launched.append(threads)
            self.current += threads
            self.peak_threads = max(self.peak_threads, self.current)
        import time
        time.sleep(0.05)
        result = Path(variant_dir) / "run" / "result.json"
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text(json.dumps({"status": "ok"}))
        with self.lock:
            self.current -= threads
        return {"returncode": 0, "timed_out": False, "wall_time": 0.05,
                "peak_rss": 0, "log": "", "oom": False}

    def test_d_post_probe_recalibration(self):
        run_study, hardware, offload, runner = mods()
        run_study._AUTO.update(threads=True, workers=True)
        run_study._MEMORY.update({"threads_per_worker": 1, "stage_workers": 10,
                                  "resume": False, "timeout_s": 60,
                                  "allow_overcommit": False})
        gate = runner.ProbeGate(10, probing=True,
                                resolve=lambda: (3, False, "probe measured: workers 3"))
        values = [{"Bamboo_OD": 50.0 + index, "Bamboo_Wall_Thickness": 8.0}
                  for index in range(7)]
        with mock.patch.object(runner, "_run_one", side_effect=self.fake_run_one), \
                mock.patch.object(runner, "cli_command", return_value=["x"]), \
                mock.patch.object(runner, "cli_path", return_value="x"), \
                mock.patch.object(runner, "stage_gate", return_value=gate), \
                mock.patch.object(run_study, "_phase_memory",
                                  return_value=(10, None)), \
                mock.patch.object(hardware, "total_cores", return_value=12):
            records = run_study._run_fea(self.study, self.study_path, values,
                                         self.tmp / "work" / "doe", 10)
        self.assertEqual(len(records), 7)
        self.assertEqual(self.launched[0], 10)            # probe alone: 10 threads
        self.assertEqual(set(self.launched[1:]), {3})     # then 3 workers x 3
        self.assertLessEqual(self.peak_threads, 10)       # never above cores - 2
        progress = runner.read_progress(self.tmp / "work" / "doe")
        self.assertTrue(progress["resources"].startswith("resources: 3 workers × 3 threads"),
                        progress["resources"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
