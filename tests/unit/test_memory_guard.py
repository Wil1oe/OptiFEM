"""T-223 (G-103): memory model calibrated from measured peak RSS, launch guard
(reduce workers / refuse, verify run, CLI override) and the runtime watchdog.

Hermetic: every memory reading comes from a fake meminfo or an explicit dict.
"""

import json
import os
import shutil
import sqlite3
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

from OptiFEM.core import db as db_mod  # noqa: E402
from OptiFEM.core import mesh_advisor as advisor  # noqa: E402
from OptiFEM.core import runner  # noqa: E402
from OptiFEM.core import study_db  # noqa: E402

GIB = 1024 ** 3
KB = 1024


def calib(**overrides):
    base = {"k": 6.0, "size": 8.0, "order": 1, "elements": 4000.0,
            "nodes": 1400.0, "wall_time_s": 4.0, "volume_mm3": 300000.0,
            "rows": 3, "source": "synthetic"}
    base.update(overrides)
    return base


def info(available_gb, total_gb=15.0):
    return {"total": int(total_gb * GIB), "available": int(available_gb * GIB)}


def write_meminfo(path, available_gb, total_gb=15.0):
    Path(path).write_text("MemTotal: %d kB\nMemFree: 1 kB\nMemAvailable: %d kB\n"
                          % (int(total_gb * GIB / 1024), int(available_gb * GIB / 1024)))
    return path


class TestCalibration(unittest.TestCase):
    def test_defaults_without_measurements(self):
        self.assertEqual(advisor.memory_calibration([]), {})
        self.assertEqual(advisor.memory_calibration(
            [{"elements": 1000, "order": 1, "peak_rss_bytes": None}]), {})
        per_run, basis = advisor.memory_per_run(135000, 1)
        self.assertGreaterEqual(advisor.DEFAULT_BYTES_PER_ELEMENT[1], 16 * KB)
        self.assertGreaterEqual(advisor.DEFAULT_BYTES_PER_ELEMENT[2], 40 * KB)
        # The hub measurement: ~2.0 GB ccx for ~135k tets at 2.5 mm order 1.
        self.assertGreater(per_run, 2.0 * GIB)
        self.assertLess(per_run, 3.0 * GIB)
        self.assertIn("135k", basis)
        two, _ = advisor.memory_per_run(135000, 2)
        self.assertGreater(two, 2 * per_run)

    def test_fit_from_two_meshes(self):
        base, bpe = 300 * 1024 ** 2, 12 * KB
        rows = [{"elements": n, "order": 1, "peak_rss_bytes": base + n * bpe}
                for n in (5000, 20000, 40000)]
        mem = advisor.memory_calibration(rows)
        # T-231: one basis per (order, contact); "1" = order 1 without contact.
        self.assertEqual(mem["1"]["method"], "fit")
        self.assertAlmostEqual(mem["1"]["base_bytes"], base, delta=1)
        self.assertAlmostEqual(mem["1"]["bytes_per_element"], bpe, delta=0.01)
        self.assertEqual(mem["1"]["rows"], 3)
        # Inside the measured range the measurement wins over the default.
        value, basis = advisor.memory_per_run(60000, 1, mem)
        self.assertEqual(value, int(round(base + 60000 * bpe)))
        self.assertIn("measured", basis)

    def test_single_mesh_ratio_and_extrapolation_floor(self):
        rows = [{"elements": 100000, "order": 1,
                 "peak_rss_bytes": advisor.DEFAULT_BASE_BYTES + 100000 * 8 * KB}]
        mem = advisor.memory_calibration(rows)
        self.assertEqual(mem["1"]["method"], "ratio")
        self.assertAlmostEqual(mem["1"]["bytes_per_element"], 8 * KB, delta=0.01)
        # Inside the measured mesh the ratio holds.
        inside, _ = advisor.memory_per_run(100000, 1, mem)
        self.assertEqual(inside, int(round(advisor.DEFAULT_BASE_BYTES + 100000 * 8 * KB)))
        # T-245 (G-129) replaces the T-231 default floor: beyond one measured
        # mesh the per-element part scales with (elements ratio)^1.2 plus a
        # 15% margin, never floored at the default 20 KB/element.
        self.assertEqual(advisor.DEFAULT_BYTES_PER_ELEMENT[1], 20 * KB)
        for elements in (150000, 1000000):
            value, basis = advisor.memory_per_run(elements, 1, mem)
            expect = 1.15 * (advisor.DEFAULT_BASE_BYTES
                             + 100000 * 8 * KB * (elements / 100000.0) ** 1.2)
            self.assertAlmostEqual(value, expect, delta=2)
            self.assertGreater(value, advisor.DEFAULT_BASE_BYTES + elements * 8 * KB)
            self.assertIn("(elements ratio)^1.2", basis)
            self.assertNotIn("floored", basis)

    def test_small_mesh_below_the_default_base(self):
        """Smoke finding: an 8 mm run peaked at ~170 MB, below the 350 MB
        default base; the base is capped at 80% of the lowest peak."""
        rows = [{"elements": 3601, "order": 1, "peak_rss_bytes": 170840064}]
        mem = advisor.memory_calibration(rows)
        self.assertAlmostEqual(mem["1"]["base_bytes"], 0.8 * 170840064, delta=1)
        self.assertLess(mem["1"]["bytes_per_element"], 16 * KB)
        # T-245: extrapolated from the measurement (one mesh: ^1.2 + 15%),
        # no default floor.
        far, _ = advisor.memory_per_run(160000, 1, mem)
        base = 0.8 * 170840064
        self.assertAlmostEqual(far, 1.15 * (base + (170840064 - base)
                                            * (160000 / 3601.0) ** 1.2), delta=2)

    def test_calibration_reads_peak_rss_from_study_db(self):
        tmp = Path(tempfile.mkdtemp(prefix="t223-cal-"))
        try:
            store = study_db.RunStore(tmp / "study.db")
            for index, (elements, peak) in enumerate(((4000, 500 * 1024 ** 2),
                                                      (16000, 700 * 1024 ** 2))):
                values = {"x": float(index)}
                store.enqueue(values)
                row = store.get(study_db.canonical_hash(values))
                variant = tmp / "variants" / row["param_hash"][:16]
                (variant / "run").mkdir(parents=True)
                (variant / "job.json").write_text(json.dumps(
                    {"mesh": {"size": 8.0 if index == 0 else 5.0, "order": 1}}))
                (variant / "run" / "result.json").write_text(json.dumps(
                    {"status": "ok", "mesh": {"elements": elements, "mesh_order": 1},
                     "results": {"mass_cad_volumes_mm3": {"A": 300000.0}}}))
                store.finish(row["run_id"], "done", wall_time=3.0,
                             result_path=str(variant / "run" / "result.json"))
                self.assertTrue(runner.record_peak(store, row["run_id"], peak))
            store.close()
            got = advisor.calibration(tmp)
            mem = got["memory"]["1"]
            self.assertEqual(mem["rows"], 2)
            self.assertAlmostEqual(mem["bytes_per_element"],
                                   200 * 1024 ** 2 / 12000.0, delta=1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_db_migration_is_idempotent(self):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE runs (run_id INTEGER PRIMARY KEY, status TEXT)")
        con.execute("INSERT INTO runs (run_id, status) VALUES (1, 'done')")
        self.assertTrue(db_mod.ensure_peak_rss_column(con))
        self.assertTrue(db_mod.ensure_peak_rss_column(con))
        db_mod.record_peak_rss(con, 1, 123456)
        self.assertEqual(con.execute("SELECT peak_rss_bytes FROM runs").fetchone()[0],
                         123456)
        memory = sqlite3.connect(":memory:")
        memory.row_factory = sqlite3.Row
        db_mod.init_db(connection=memory)
        columns = [row[1] for row in memory.execute("PRAGMA table_info(runs)")]
        self.assertIn("peak_rss_bytes", columns)


class TestPlan(unittest.TestCase):
    def test_reserve_and_budget_use_mem_available(self):
        self.assertEqual(advisor.reserve_bytes(8 * GIB), 2 * GIB)
        self.assertEqual(advisor.reserve_bytes(64 * GIB), int(0.15 * 64 * GIB))
        tmp = Path(tempfile.mkdtemp(prefix="t223-mi-"))
        try:
            path = tmp / "meminfo"
            path.write_text("MemTotal: 16000000 kB\nMemFree: 100 kB\n"
                            "MemAvailable: 9000000 kB\n")
            got = advisor.meminfo(path)
            self.assertEqual(got["available"], 9000000 * 1024)  # not MemFree
            budget = advisor.memory_budget(got)
            self.assertEqual(budget["budget"],
                             9000000 * 1024 - int(0.15 * 16000000 * 1024))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_workers_reduced_to_fit(self):
        c = calib()
        per_run = advisor.memory_per_run(advisor.elements_at(2.5, c), 1)[0]
        mem = info(available_gb=(3 * per_run) / GIB + 2.25 + 0.01)
        plan = advisor.memory_plan(2.5, 1, 4, calib=c, info=mem)
        self.assertTrue(plan["ok"])
        self.assertTrue(plan["reduced"])
        self.assertEqual(plan["workers"], 3)
        self.assertIn("workers reduced 4 -> 3", plan["message"])

    def test_refuses_when_one_worker_does_not_fit(self):
        c = calib()
        plan = advisor.memory_plan(2.5, 1, 4, calib=c, info=info(3.5))
        self.assertTrue(plan["refuse"])
        self.assertFalse(plan["ok"])
        # T-231: the message names the basis when it is the default.
        self.assertRegex(plan["message"],
                         r"mesh 2\.5 mm needs ~[0-9.]+ GB per run \(default \(no "
                         r"measurement yet\), order 1\); [0-9.]+ GB "
                         r"available after reserve; try >= [0-9.]+ mm")
        self.assertGreater(plan["fit_size_mm"], 2.5)
        # The suggested size really fits one run.
        fit = advisor.memory_plan(plan["fit_size_mm"], 1, 1, calib=c, info=info(3.5))
        self.assertFalse(fit["refuse"])

    def test_verify_run_checked_separately(self):
        c = calib()
        per_run = advisor.memory_per_run(advisor.elements_at(2.5, c), 1)[0]
        # Room for one DOE run but not for the ~3.4x verify run.
        mem = info(available_gb=per_run / GIB + 2.25 + 0.2)
        no_verify = advisor.memory_plan(2.5, 1, 1, calib=c, info=mem)
        self.assertTrue(no_verify["ok"])
        plan = advisor.memory_plan(2.5, 1, 1, calib=c, info=mem, include_verify=True)
        # T-250 (G-128): no refusal; the finest verify size that fits.
        self.assertFalse(plan["refuse"])
        self.assertTrue(plan["verify_limited"])
        self.assertIn("verify mesh limited by memory", plan["message"])
        self.assertGreater(plan["verify_size"], plan["verify_requested_size"])
        self.assertLessEqual(plan["verify_size"], 2.5)
        self.assertLessEqual(plan["verify_per_run_bytes"], plan["budget_bytes"])
        self.assertGreaterEqual(plan["verify_workers"], 1)

    def test_estimate_shows_per_run_total_and_verify(self):
        est = advisor.estimate(2.5, 1, calib(), samples=24, workers=4)
        self.assertEqual(est["memory_total_bytes"], 4 * est["memory_bytes"])
        self.assertGreater(est["verify_memory_bytes"], 3 * est["memory_bytes"] -
                           3 * advisor.DEFAULT_BASE_BYTES)
        text = "\n".join(advisor.estimate_lines(est))
        self.assertIn("x 4 workers", text)
        self.assertIn("verify run", text)

    def test_no_basis_never_admits_the_requested_workers(self):
        """T-231 (G-112): 'runtime watchdog only' is gone. Nothing known at
        all (no calibration, no volume): 1 worker, and the plan says so."""
        plan = advisor.memory_plan(2.5, 1, 4, calib=None, info=info(1.0))
        self.assertTrue(plan["ok"])
        self.assertFalse(plan["available"])
        self.assertEqual(plan["workers"], 1)
        self.assertTrue(plan["reduced"])
        self.assertTrue(plan["probe"])
        self.assertIn("no geometry volume", plan["basis"])
        self.assertIn("admitting 1 worker", plan["message"])
        self.assertNotIn("watchdog only", plan["basis"] + plan["message"])

    def test_recommendation_capped_to_one_worker(self):
        bbox = {"diag_mm": 150.0, "min_extent_mm": 50.0}
        payload = advisor.advice({}, bbox=bbox, calib=calib(), free_ram=int(3.5 * GIB),
                                 total_ram=15 * GIB)
        self.assertGreater(payload["recommended"], 3.0)
        self.assertEqual(payload["basis"]["uncapped_mm"], 3.0)
        self.assertIn("verify run) fits", payload["basis"]["text"])
        plan = advisor.memory_plan(payload["recommended"], 1, 1, calib=calib(),
                                   info=info(3.5))
        self.assertFalse(plan["refuse"])
        roomy = advisor.advice({}, bbox=bbox, calib=calib(), free_ram=64 * GIB,
                               total_ram=128 * GIB)
        self.assertEqual(roomy["recommended"], 3.0)


class TestRunnerGuard(unittest.TestCase):
    STUDY = {"mesh": {"size": 2.5, "order": 1}}

    def test_memory_guard_reduces_refuses_and_override(self):
        c = calib()
        workers, plan = runner.memory_guard(self.STUDY, 4, calib=c, info=info(7.0))
        self.assertLess(workers, 4)
        self.assertTrue(plan["reduced"])
        with self.assertRaises(runner.RunnerMemoryError) as ctx:
            runner.memory_guard(self.STUDY, 4, calib=c, info=info(3.0))
        self.assertIn("try >=", str(ctx.exception))
        workers, plan = runner.memory_guard(self.STUDY, 4, calib=c, info=info(3.0),
                                            allow_overcommit=True)
        self.assertEqual(workers, 4)
        self.assertTrue(plan["overcommit"])

    def test_cli_has_the_override_flag(self):
        from OptiFEM.cli import run_study
        source = Path(run_study.__file__).read_text(encoding="utf-8")
        self.assertIn("--allow-memory-overcommit", source)

        class Args:
            study = str(ROOT / "study.json")
            samples, workers, seed = 2, 2, 0
            resume = False
            keep_bulk = None
            stub_script = None
            mesh_size = None
            mesh_order = None
            allow_memory_overcommit = True

        command = run_study._detach_command(Args, Path("/x"))
        self.assertIn("--allow-memory-overcommit", command)


class TestWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t223-wd-"))
        self.meminfo = self.tmp / "meminfo"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_low_memory_stops_launching(self):
        write_meminfo(self.meminfo, available_gb=1.0, total_gb=8.0)  # reserve 2 GB
        guard = runner.CampaignGuard(self.tmp, meminfo_path=str(self.meminfo),
                                     wait_s=0.2, interval=0.05)
        self.assertTrue(guard.memory_low())
        self.assertEqual(guard.may_launch(), "memory")
        self.assertTrue(guard.summary()["memory_stopped"])
        write_meminfo(self.meminfo, available_gb=6.0, total_gb=8.0)
        guard2 = runner.CampaignGuard(self.tmp, meminfo_path=str(self.meminfo))
        self.assertEqual(guard2.may_launch(), "ok")

    def test_critical_memory_kills_newest_run_with_r001(self):
        write_meminfo(self.meminfo, available_gb=6.0, total_gb=8.0)
        guard = runner.CampaignGuard(self.tmp, meminfo_path=str(self.meminfo),
                                     interval=0.05)
        job = self.tmp / "variants" / "v1" / "job.json"
        job.parent.mkdir(parents=True)
        job.write_text("{}")
        script = self.tmp / "sleeper.py"
        script.write_text("import sys, time\ntime.sleep(30)\n")
        guard.start()
        holder = {}

        def flip():
            time.sleep(0.5)
            write_meminfo(self.meminfo, available_gb=0.5, total_gb=8.0)

        import threading
        threading.Thread(target=flip, daemon=True).start()
        started = time.time()
        try:
            outcome = runner._run_one([sys.executable, str(script)], job, job.parent,
                                      timeout=20, stub=True, guard=guard)
        finally:
            guard.stop()
        self.assertLess(time.time() - started, 15)
        self.assertTrue(outcome["oom"])
        self.assertIn(runner.OOM_TEXT, outcome["log"])
        self.assertEqual(runner.classify_failure(outcome["log"], outcome["returncode"]),
                         "R001")
        self.assertEqual(guard.summary()["oom_killed"], 1)
        # The spawned worker was recorded for --stop.
        entries = runner.read_workers(self.tmp)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["job"], str(job))

    def test_r001_in_taxonomies(self):
        from OptiFEM.core import report
        from OptiFEM.gui import run_tab
        self.assertIn("R001", runner.FAILURE_MESSAGES)
        self.assertIn("out of memory", runner.FAILURE_MESSAGES["R001"])
        self.assertIn("R001", report.FAILURE_CLASSES)
        title, _hint = run_tab.failure_text("R001")
        self.assertIn("Out of memory", title)
        line = report.failure_taxonomy([{"status": "failed", "failure_code": "R001"},
                                        {"status": "ok"}])
        self.assertIn("R001", line)


class TestPeakRss(unittest.TestCase):
    def test_peak_covers_the_process_tree(self):
        """A child in its own session (like ccx) counts toward the peak."""
        tmp = Path(tempfile.mkdtemp(prefix="t223-rss-"))
        try:
            child = tmp / "child.py"
            child.write_text("import time\nblob = bytearray(120 * 1024 * 1024)\n"
                             "for i in range(0, len(blob), 4096):\n    blob[i] = 1\n"
                             "time.sleep(2.0)\n")
            parent = tmp / "parent.py"
            parent.write_text(
                "import subprocess, sys\n"
                "p = subprocess.Popen([sys.executable, %r], start_new_session=True)\n"
                "p.wait()\n" % str(child))
            job = tmp / "variants" / "v" / "job.json"
            job.parent.mkdir(parents=True)
            job.write_text("{}")
            outcome = runner._run_one([sys.executable, str(parent)], job, job.parent,
                                      timeout=30, stub=True)
            self.assertEqual(outcome["returncode"], 0, outcome["log"])
            self.assertGreater(outcome["peak_rss"], 120 * 1024 * 1024)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
