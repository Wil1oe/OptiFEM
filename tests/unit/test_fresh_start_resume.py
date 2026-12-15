"""T-235 (G-116): a fresh Start never leaves a stale 'done' row over a
sample it re-solves; Resume counts a sample done only with a complete
result of its latest solve; export refuses truncated results with an
actionable message instead of 'VTU scalar ranges missing'.

The operator's sequence: a full optimize finished; Start (fresh) again with
the same seed/mesh re-solved the same samples in the same variant folders
without resetting the rows; Stop killed one sample mid-solve (job.frd 80 B,
job.dat 0 B) while its old result.json and its 'done' row survived; Resume
reused all 24 and export crashed on the truncated baseline frd.

Hermetic: no FreeCAD, no solver (a fake _run_one that writes what the real
worker writes, or the stub variant for run_batch).
"""

import contextlib
import io
import json
import os
import shutil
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

import importlib  # noqa: E402
import importlib.util  # noqa: E402

from runner.childcmd import python_child  # noqa: E402
from tests.envguard import fake_meminfo  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "study_small"
STUB = ROOT / "tools" / "stub_variant.py"

_spec = importlib.util.spec_from_file_location(
    "optifem_worker_t235", ROOT / "Mod" / "OptiFEM" / "worker.py")


def _worker():
    module = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(module)
    return module


def _modules():
    """The OptiFEM modules in sys.modules now (another test may have
    re-imported the package; run_study imports helpers at call time)."""
    global run_study, result_signature, runner, study_db, run_tab, mesh_settings
    run_study = importlib.import_module("OptiFEM.cli.run_study")
    result_signature = importlib.import_module("OptiFEM.core.result_signature")
    runner = importlib.import_module("OptiFEM.core.runner")
    study_db = importlib.import_module("OptiFEM.core.study_db")
    run_tab = importlib.import_module("OptiFEM.gui.run_tab")
    mesh_settings = importlib.import_module("OptiFEM.core.mesh_settings")


_modules()

MSH = """$MeshFormat
2.2 0 8
$EndMeshFormat
$Nodes
8
1 0 0 0
2 1 0 0
3 1 1 0
4 0 1 0
5 0 0 1
6 1 0 1
7 1 1 1
8 0 1 1
$EndNodes
$Elements
1
1 5 2 0 0 1 2 3 4 5 6 7 8
$EndElements
"""

FRD = """    1C
    1Uoptifem-test
 -4  DISP        4    1
 -5  D1          1    2    1    0
 -5  D2          1    2    2    0
 -5  D3          1    2    3    0
 -5  ALL         1    2    0    0
 -1         3 3.00000E-01 4.00000E-01 0.00000E+00
 -1         7 0.00000E+00 0.00000E+00 %(scale).5E
 -3
 -4  STRESS      6    1
 -5  SXX         1    4    1    1
 -5  SYY         1    4    2    2
 -5  SZZ         1    4    3    3
 -5  SXY         1    4    1    2
 -5  SYZ         1    4    2    3
 -5  SZX         1    4    3    1
 -1         3 1.00000E+02 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00
 -1         7 0.00000E+00 2.00000E+02 0.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00
 -3
 9999
"""
TRUNCATED_FRD = "    1C\n    1Uoptifem-test-1fa915f828" + " " * 43 + "\n"
assert len(TRUNCATED_FRD) == 80


def quiet(function, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()) as out, \
            contextlib.redirect_stderr(io.StringIO()) as err:
        value = function(*args, **kwargs)
    return value, out.getvalue() + err.getvalue()


def write_complete(variant, scale=1.0, mass=1.0):
    """What the real worker leaves after a successful solve: mesh, job.frd,
    job.dat, then result.json last with the job's run token and the sizes
    of the files it parsed."""
    variant = Path(variant)
    run = variant / "run"
    run.mkdir(parents=True, exist_ok=True)
    job = json.loads((variant / "job.json").read_text())
    (run / "Block.msh").write_text(MSH)
    (run / "job.frd").write_text(FRD % {"scale": scale})
    (run / "job.dat").write_text("forces\n")
    payload = {"status": "ok", "mesh": {"mesh_size": 8.0, "mesh_order_requested": 1},
               "results": {"mass_kg": mass, "max_stress_mpa": 1.0 + scale,
                           "max_displacement_mm": scale},
               "outputs": {"job.frd": (run / "job.frd").stat().st_size,
                           "job.dat": (run / "job.dat").stat().st_size},
               "complete": True}
    if job.get("result_signature"):
        payload["result_signature"] = job["result_signature"]
    if job.get("run_token"):
        payload["run_token"] = job["run_token"]
    (run / "result.json").write_text(json.dumps(payload))
    return run / "result.json"


def write_killed(variant):
    """A solve killed mid-run: partial frd (80 B), empty dat, no result."""
    run = Path(variant) / "run"
    run.mkdir(parents=True, exist_ok=True)
    (run / "Block.msh").write_text(MSH)
    (run / "job.frd").write_text(TRUNCATED_FRD)
    (run / "job.dat").write_text("")


class Case(unittest.TestCase):
    def setUp(self):
        _modules()
        self.tmp = Path(tempfile.mkdtemp(prefix="t235-"))
        shutil.copytree(FIXTURE, self.tmp / "study")
        self.study_path = self.tmp / "study" / "study.json"
        self.model = self.tmp / "study" / "model.FCStd"
        past = time.time() - 10000
        os.utime(self.model, (past, past))
        self.workdir = self.tmp / "run"
        mesh_settings.clear_override()

    def tearDown(self):
        mesh_settings.clear_override()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def study(self):
        return json.loads(self.study_path.read_text())

    def sig(self, mesh=None):
        return result_signature.for_study(self.study(), self.model, mesh=mesh)


# ------------------------------------------------------------- optimize
class OptimizeCase(Case):
    VALUES = [{"Length": 16.0 + i, "Width": 17.0 + 0.5 * i, "Height": 20}
              for i in range(6)]

    def run_fea(self, values, store_dir, resume, plan=None, mesh_override=None):
        """_run_fea with a fake worker. plan[i] is what the i-th launch
        does: 'ok' (complete result) or 'kill' (partial files, then Stop as
        the GUI does: the stop flag, the worker killed)."""
        launched = []
        plan = list(plan or [])
        workdir = self.workdir

        def fake_run_one(command, job_path, variant_dir, timeout, guard=None,
                         registry=None, stub=False):
            index = len(launched)
            launched.append(Path(variant_dir).name)
            action = plan[index] if index < len(plan) else "ok"
            # The runner cleared run/ and marked the row running first.
            assert not (Path(variant_dir) / "run" / "result.json").exists()
            if action == "kill":
                write_killed(variant_dir)
                runner.write_stop_flag(workdir)
                return {"returncode": -9, "timed_out": False, "wall_time": 0.1,
                        "peak_rss": 0, "log": "killed", "oom": False}
            write_complete(variant_dir, scale=1.0 + index)
            return {"returncode": 0, "timed_out": False, "wall_time": 0.1,
                    "peak_rss": 0, "log": "", "oom": False}

        core_runner = importlib.import_module("OptiFEM.core.runner")
        saved = dict(run_study._MEMORY)
        run_study._MEMORY.update({"resume": resume, "timeout_s": 60,
                                  "started": time.time(), "root": str(workdir),
                                  "stores": {}, "signatures": {}})
        stopped = None
        try:
            with fake_meminfo(), \
                    mock.patch.object(core_runner, "_run_one", side_effect=fake_run_one), \
                    mock.patch.object(core_runner, "cli_command", return_value=["x"]), \
                    mock.patch.object(core_runner, "cli_path", return_value="x"):
                try:
                    records, log = quiet(run_study._run_fea, self.study(),
                                         self.study_path, values, store_dir, 1,
                                         mesh_override=mesh_override)
                except SystemExit as exc:
                    records, log, stopped = None, "", str(exc)
            memory = dict(run_study._MEMORY)
        finally:
            run_study._MEMORY.clear()
            run_study._MEMORY.update(saved)
        return {"records": records, "launched": launched, "log": log,
                "memory": memory, "stopped": stopped}

    def rows(self, store_dir):
        store = study_db.RunStore(Path(store_dir) / "study.db")
        try:
            return store.rows()
        finally:
            store.close()

    def variant(self, store_dir, values):
        digest = study_db.canonical_hash(values)
        row = [r for r in self.rows(store_dir) if r["param_hash"] == digest][-1]
        return study_db.variant_dir(store_dir, row), row


class TestOperatorSequence(OptimizeCase):
    def test_full_run_fresh_start_stop_resume_export(self):
        doe = self.workdir / "doe"
        # 1. A full run.
        first = self.run_fea(self.VALUES, doe, resume=False)
        self.assertIsNone(first["stopped"])
        self.assertEqual(len(first["launched"]), 6)
        self.assertEqual([r["status"] for r in self.rows(doe)], ["done"] * 6)
        first_results = {Path(rec["result_path"]).parent.parent.name:
                         json.loads(Path(rec["result_path"]).read_text())["run_token"]
                         for rec in first["records"]}

        # 2. Start again (fresh, same samples): sample 1 finishes, sample 2
        #    is killed mid-solve by Stop.
        second = self.run_fea(self.VALUES, doe, resume=False, plan=["ok", "kill"])
        self.assertIn("stopped by user", second["stopped"])
        self.assertEqual(len(second["launched"]), 2)
        rows = {r["param_hash"]: r for r in self.rows(doe)}
        statuses = [rows[study_db.canonical_hash(v)]["status"] for v in self.VALUES]
        self.assertEqual(statuses.count("done"), 1, statuses)
        self.assertEqual(statuses.count("pending"), 5, statuses)
        self.assertNotIn("running", statuses)
        finished, killed = second["launched"]
        killed_dir = doe / "variants" / killed
        self.assertFalse((killed_dir / "run" / "result.json").exists(),
                         "no stale result.json beside the partial frd")
        self.assertEqual((killed_dir / "run" / "job.frd").stat().st_size, 80)
        previous = killed_dir / "run.previous" / "result.json"
        self.assertTrue(previous.is_file(), "the earlier result is kept aside")
        self.assertEqual(json.loads(previous.read_text())["run_token"],
                         first_results[killed])
        for name in first_results:
            if name in (finished, killed):
                continue
            # Never-started samples: pending, earlier result aside.
            self.assertFalse((doe / "variants" / name / "run").exists())
            self.assertTrue((doe / "variants" / name / "run.previous" /
                             "result.json").is_file())
        progress = runner.read_progress(doe)
        self.assertEqual(progress.get("kept_aside"), 6)
        self.assertIn("fresh start: re-solving 6 samples", progress["reuse_text"])
        self.assertIn("6 earlier results kept aside", progress["reuse_text"])

        # 3. Resume: exactly the samples the fresh run did not complete.
        runner.clear_stop_flags(self.workdir)
        third = self.run_fea(self.VALUES, doe, resume=True)
        self.assertIsNone(third["stopped"])
        self.assertEqual(sorted(third["launched"]),
                         sorted(name for name in first_results if name != finished))
        self.assertIn(killed, third["launched"])
        self.assertNotIn(finished, third["launched"])
        self.assertIn("resuming: reusing 1 finished sample with the same mesh/inputs",
                      third["log"])
        self.assertIn("5 to run", third["log"])
        self.assertEqual([r["status"] for r in self.rows(doe)], ["done"] * 6)
        self.assertEqual(sum(1 for rec in third["records"] if rec.get("kept")), 1)
        progress = runner.read_progress(doe)
        self.assertEqual((progress["total"], progress["done"], progress["reused"]),
                         (6, 6, 1))
        for record in third["records"]:
            check = result_signature.check_result(Path(record["result_path"]).parent.parent)
            self.assertTrue(check["ok"], check["reason"])

        # 4. Export (VTU set: baseline + optimum) succeeds.
        signature = self.sig()["signature"]
        chosen = self.VALUES[3]
        (self.workdir / "optimization.json").write_text(json.dumps({
            "status": "passed", "chosen": {"values": chosen}, "pareto": [],
            "stores": [{"path": "doe", "phase": "doe", "signature": signature,
                        "hashes": [study_db.canonical_hash(v) for v in self.VALUES]}]}))
        export_dir = self.workdir / "export"
        (pvd, manifest), log = quiet(run_study._export_vtu_collection, self.study(),
                                     self.workdir, export_dir, {"values": chosen}, [])
        self.assertTrue(Path(pvd).is_file())
        self.assertEqual(manifest["order"], ["baseline", "optimum"])
        self.assertEqual(manifest["baseline"]["hash"],
                         study_db.canonical_hash(self.VALUES[0]))

    def test_resume_after_crash_with_partial_frd_and_old_result_reruns(self):
        """The operator's damaged folder as the old code left it: row
        'done', result.json from the first solve, job.json rewritten by the
        fresh Start, job.frd 80 B. Resume re-runs it and says so."""
        doe = self.workdir / "doe"
        self.run_fea(self.VALUES, doe, resume=False)
        variant, row = self.variant(doe, self.VALUES[0])
        old = time.time() - 3600
        os.utime(variant / "run" / "result.json", (old, old))
        payload = json.loads((variant / "run" / "result.json").read_text())
        payload.pop("run_token", None)
        payload.pop("outputs", None)          # an old worker recorded neither
        (variant / "run" / "result.json").write_text(json.dumps(payload))
        os.utime(variant / "run" / "result.json", (old, old))
        job = json.loads((variant / "job.json").read_text())
        job.pop("run_token", None)
        (variant / "job.json").write_text(json.dumps(job))   # newer than result
        (variant / "run" / "job.frd").write_text(TRUNCATED_FRD)
        (variant / "run" / "job.dat").write_text("")
        self.assertEqual(row["status"], "done")

        resumed = self.run_fea(self.VALUES, doe, resume=True)
        self.assertEqual(resumed["launched"], [variant.name])
        self.assertIn("1 incomplete result (re-run)", resumed["log"])
        self.assertIn("sample %s: result incomplete (job.frd 80 B, truncated); "
                      "re-run with Resume" % row["param_hash"][:8], resumed["log"])
        self.assertIn("reusing 5 finished samples", resumed["log"])
        progress = runner.read_progress(doe)
        self.assertEqual((progress["done"], progress["reused"],
                          progress["incomplete"]), (6, 5, 1))
        self.assertTrue(result_signature.check_result(variant)["ok"])
        display = run_tab.progress_display("optimize", {"progress": progress})
        self.assertIn("1 incomplete (re-run)", display["label"])

    def test_stale_result_from_earlier_token_is_not_reused(self):
        doe = self.workdir / "doe"
        self.run_fea(self.VALUES, doe, resume=False)
        variant, _row = self.variant(doe, self.VALUES[2])
        runner.write_job(variant / "job.json",
                         json.loads((variant / "job.json").read_text()))
        resumed = self.run_fea(self.VALUES, doe, resume=True)
        self.assertEqual(resumed["launched"], [variant.name])
        self.assertIn("result.json from an earlier solve (run token differs)",
                      resumed["log"])

    def test_verify_phase_fresh_and_resume_behave_the_same(self):
        verify = self.workdir / "verify"
        fine = {"size": 4, "order": 1}
        first = self.run_fea(self.VALUES[:2], verify, resume=False,
                             mesh_override=fine)
        self.assertEqual(len(first["launched"]), 2)
        again = self.run_fea(self.VALUES[:2], verify, resume=False,
                             mesh_override=fine, plan=["kill"])
        self.assertIn("stopped by user", again["stopped"])
        self.assertEqual([r["status"] for r in self.rows(verify)],
                         ["pending", "pending"])
        runner.clear_stop_flags(self.workdir)
        resumed = self.run_fea(self.VALUES[:2], verify, resume=True,
                               mesh_override=fine)
        self.assertEqual(len(resumed["launched"]), 2)
        self.assertEqual([r["status"] for r in self.rows(verify)], ["done", "done"])

    def test_plan_only_reports_the_incomplete_sample(self):
        from OptiFEM.core import doe as doe_mod
        from OptiFEM.core import parameters
        space = parameters.build_space(self.study())
        active = run_study._active_variables(space)
        values = [run_study._values_from_norm(space, row)
                  for row in doe_mod.latin_hypercube(4, len(active), 0)]
        doe = self.workdir / "doe"
        self.run_fea(values, doe, resume=False)
        variant, row = self.variant(doe, values[0])
        (variant / "run" / "job.frd").write_text(TRUNCATED_FRD)
        db = doe / "study.db"
        before = db.read_bytes()
        plan, log = quiet(run_study.optimize_reuse_plan, self.study_path,
                          self.workdir, samples=4, seed=0, resume=True)
        self.assertEqual((plan["reused"], plan["incomplete"], plan["to_run"]),
                         (3, 1, 1))
        states = {item["param_hash"]: item["state"] for item in plan["rows"]}
        self.assertEqual(states[row["param_hash"]], "incomplete")
        self.assertIn("1 incomplete result (re-run)", log)
        self.assertIn("job.frd 80 B, truncated", log)
        self.assertEqual(db.read_bytes(), before, "plan-only never writes")
        fresh, log = quiet(run_study.optimize_reuse_plan, self.study_path,
                           self.workdir, samples=4, seed=0, resume=False)
        self.assertEqual((fresh["to_run"], fresh["kept_aside"]), (4, 3))
        self.assertIn("fresh start: re-solving 4 samples", log)


# ----------------------------------------------------------------- export
class TestExportIncomplete(OptimizeCase):
    def prepare(self):
        doe = self.workdir / "doe"
        self.run_fea(self.VALUES, doe, resume=False)
        signature = self.sig()["signature"]
        (self.workdir / "optimization.json").write_text(json.dumps({
            "status": "passed", "chosen": {"values": self.VALUES[3]},
            "pareto": [{"values": self.VALUES[4], "mass_kg": 1.0}],
            "stores": [{"path": "doe", "phase": "doe", "signature": signature,
                        "hashes": [study_db.canonical_hash(v) for v in self.VALUES]}]}))
        return doe

    def export(self, pareto=()):
        return quiet(run_study._export_vtu_collection, self.study(), self.workdir,
                     self.workdir / "export", {"values": self.VALUES[3]},
                     list(pareto))

    def test_truncated_baseline_gives_the_actionable_message(self):
        doe = self.prepare()
        variant, row = self.variant(doe, self.VALUES[0])
        (variant / "run" / "job.frd").write_text(TRUNCATED_FRD)
        with self.assertRaises(run_study.ExportError) as ctx:
            self.export()
        text = str(ctx.exception)
        self.assertRegex(text, r"^baseline (nominal model|DOE row 0) is incomplete")
        self.assertIn("sample %s: result incomplete" % row["param_hash"][:8], text)
        self.assertIn("job.frd 80 B", text)
        self.assertIn("run --optimize --resume first", text)
        self.assertNotIn("VTU scalar ranges missing", text)

    def test_truncated_legacy_frd_without_record(self):
        doe = self.prepare()
        variant, row = self.variant(doe, self.VALUES[3])
        payload = json.loads((variant / "run" / "result.json").read_text())
        payload.pop("outputs")
        (variant / "run" / "result.json").write_text(json.dumps(payload))
        (variant / "run" / "job.frd").write_text(TRUNCATED_FRD)
        with self.assertRaises(run_study.ExportError) as ctx:
            self.export()
        self.assertIn("chosen optimum is incomplete: sample %s" % row["param_hash"][:8],
                      str(ctx.exception))

    def test_broken_pareto_point_is_left_out_with_a_warning(self):
        doe = self.prepare()
        variant, row = self.variant(doe, self.VALUES[4])
        (variant / "run" / "job.frd").write_text(TRUNCATED_FRD)
        (pvd, manifest), log = self.export(
            pareto=[{"values": self.VALUES[4], "mass_kg": 1.0}])
        self.assertEqual(manifest["order"], ["baseline", "optimum"])
        self.assertIn("Pareto point left out of the VTU set: sample %s"
                      % row["param_hash"][:8], log)

    def test_csv_rows_mark_incomplete_results(self):
        doe = self.prepare()
        variant, row = self.variant(doe, self.VALUES[1])
        (variant / "run" / "job.frd").write_text(TRUNCATED_FRD)
        rows, _log = quiet(run_study._export_rows, self.study(), self.workdir)
        by_hash = {item["param_hash"]: item for item in rows}
        item = by_hash[row["param_hash"]]
        self.assertEqual(item["status"], "missing_result")
        self.assertIn("run --optimize --resume first", item["reason"])
        self.assertEqual(sum(1 for r in rows if r["status"] == "done"), 5)

    def test_zero_ranges_name_the_sample(self):
        doe = self.prepare()
        variant, row = self.variant(doe, self.VALUES[0])
        frd = variant / "run" / "job.frd"
        frd.write_text(FRD % {"scale": 0.0})
        text = frd.read_text().replace("3.00000E-01 4.00000E-01", "0.00000E+00 0.00000E+00")
        text = text.replace("1.00000E+02", "0.00000E+00").replace("2.00000E+02",
                                                                  "0.00000E+00")
        frd.write_text(text)
        payload = json.loads((variant / "run" / "result.json").read_text())
        payload["outputs"]["job.frd"] = frd.stat().st_size
        (variant / "run" / "result.json").write_text(json.dumps(payload))
        with self.assertRaises(run_study.ExportError) as ctx:
            self.export()
        text = str(ctx.exception)
        self.assertIn("baseline is sample %s" % row["param_hash"][:8], text)
        self.assertIn("run --optimize --resume first", text)


# -------------------------------------------------------------- run_batch
class TestRunBatch(Case):
    def batch(self, samples, resume=False):
        return quiet(runner.run_batch, self.study_path, samples=samples, workers=2,
                     workdir=self.workdir, command=python_child(STUB), stub=True,
                     resume=resume, progress_token="T")

    def test_fresh_start_resolves_and_keeps_earlier_results_aside(self):
        first, _ = self.batch(4)
        self.assertEqual(first["completed"], 4)
        second, log = self.batch(4)
        self.assertEqual(len(second["variants"]), 4, "fresh Start re-solves")
        self.assertEqual(second["reuse"]["kept_aside"], 4)
        self.assertIn("fresh start: re-solving 4 samples", log)
        self.assertIn("4 earlier results kept aside", log)
        self.assertEqual(len(list(self.workdir.glob("variants/*/run.previous/result.json"))), 4)
        store = study_db.RunStore(self.workdir / "study.db")
        rows = store.rows()
        store.close()
        self.assertEqual(len(rows), 4, "same rows, never duplicated")
        self.assertTrue(all(r["status"] == "done" and r["attempt"] >= 2 for r in rows))
        third, log = self.batch(4, resume=True)
        self.assertEqual(len(third["variants"]), 0)
        self.assertIn("resuming: reusing 4 finished samples", log)

    def test_resume_reruns_a_done_row_with_a_truncated_frd(self):
        self.batch(3)
        store = study_db.RunStore(self.workdir / "study.db")
        row = store.rows()[0]
        store.close()
        variant = study_db.variant_dir(self.workdir, row)
        (variant / "run" / "job.frd").write_text(TRUNCATED_FRD)
        summary, log = self.batch(3, resume=True)
        self.assertEqual(len(summary["variants"]), 1)
        self.assertEqual(summary["reuse"]["incomplete"], 1)
        self.assertIn("1 incomplete result (re-run)", log)
        self.assertIn("sample %s: result incomplete" % row["param_hash"][:8], log)
        progress = runner.read_progress(self.workdir)
        self.assertEqual((progress["done"], progress["reused"], progress["incomplete"]),
                         (3, 2, 1))

    def test_fresh_start_resets_rows_before_any_worker(self):
        """A Stop before the first sample leaves every re-solved row
        pending, never 'done' with files that are about to be replaced."""
        self.batch(3)
        runner.write_stop_flag(self.workdir)
        with mock.patch.object(runner, "clear_stop_flags"):
            summary, _log = quiet(runner.run_batch, self.study_path, samples=3,
                                  workers=1, workdir=self.workdir,
                                  command=python_child(STUB), stub=True,
                                  progress_token="T")
        self.assertTrue(summary["stopped"])
        self.assertEqual(summary["counts"]["done"], 0)
        self.assertEqual(summary["counts"]["pending"], 3)


# ------------------------------------------------- result / worker / store
class TestCheckResult(Case):
    def variant(self, token="A"):
        variant = self.tmp / "v"
        variant.mkdir(parents=True, exist_ok=True)
        (variant / "job.json").write_text(json.dumps({"run_token": token}))
        write_complete(variant)
        return variant

    def test_complete(self):
        self.assertTrue(result_signature.check_result(self.variant())["ok"])

    def test_token_mismatch(self):
        variant = self.variant()
        (variant / "job.json").write_text(json.dumps({"run_token": "B"}))
        check = result_signature.check_result(variant)
        self.assertFalse(check["ok"])
        self.assertIn("earlier solve", check["reason"])

    def test_recorded_size_mismatch(self):
        variant = self.variant()
        with open(variant / "run" / "job.frd", "a") as handle:
            handle.write("x")
        check = result_signature.check_result(variant)
        self.assertIn("overwritten or truncated (the solve wrote", check["reason"])

    def test_missing_recorded_frd_unless_pruned(self):
        variant = self.variant()
        (variant / "run" / "job.frd").unlink()
        self.assertFalse(result_signature.check_result(variant)["ok"])
        payload = json.loads((variant / "run" / "result.json").read_text())
        payload["pruned"] = True
        (variant / "run" / "result.json").write_text(json.dumps(payload))
        self.assertTrue(result_signature.check_result(variant)["ok"])

    def test_other_signature_and_failed(self):
        variant = self.variant()
        payload = json.loads((variant / "run" / "result.json").read_text())
        payload["result_signature"] = {"signature": "f" * 64}
        (variant / "run" / "result.json").write_text(json.dumps(payload))
        self.assertIn("another signature",
                      result_signature.check_result(variant, "e" * 64)["reason"])
        payload["status"] = "failed"
        (variant / "run" / "result.json").write_text(json.dumps(payload))
        self.assertIn("status failed", result_signature.check_result(variant)["reason"])

    def test_retire_keeps_complete_and_discards_partial(self):
        variant = self.variant()
        self.assertEqual(runner.retire_run(variant), "kept")
        self.assertTrue((variant / "run.previous" / "result.json").is_file())
        write_killed(variant)
        self.assertEqual(runner.retire_run(variant), "discarded")
        self.assertFalse((variant / "run").exists())
        self.assertTrue((variant / "run.previous" / "result.json").is_file(),
                        "a partial solve never replaces the last good result")
        self.assertIsNone(runner.retire_run(variant))

    def test_write_job_gives_a_fresh_token(self):
        path = self.tmp / "job.json"
        first = runner.write_job(path, {"id": "x"})["run_token"]
        second = runner.write_job(path, {"id": "x"})["run_token"]
        self.assertNotEqual(first, second)
        self.assertEqual(json.loads(path.read_text())["run_token"], second)
        self.assertNotIn("run_token", result_signature.inputs_payload(
            json.loads(path.read_text())))


class TestWorkerWrite(Case):
    def test_result_is_atomic_and_carries_the_token(self):
        worker = _worker()
        target = self.tmp / "run" / "result.json"
        calls = []
        real_replace = os.replace

        def spy(src, dst):
            calls.append((Path(src).name, Path(dst).name))
            self.assertFalse(Path(dst).exists(), "never written in place")
            self.assertTrue(json.loads(Path(src).read_text())["status"] == "ok")
            return real_replace(src, dst)

        with mock.patch.object(worker.os, "replace", side_effect=spy):
            worker.write_result(target, {"status": "ok"}, {"run_token": "tok"})
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][0].endswith(".tmp"))
        self.assertEqual(json.loads(target.read_text()),
                         {"status": "ok", "run_token": "tok"})
        self.assertEqual(list(target.parent.glob("*.tmp")), [])

    def test_a_new_solve_removes_the_earlier_result(self):
        worker = _worker()
        run = self.tmp / "run"
        run.mkdir()
        (run / "result.json").write_text("{}")
        worker.invalidate_result({"result": "result.json"}, run)
        self.assertFalse((run / "result.json").exists())

    def test_output_sizes(self):
        worker = _worker()
        frd = self.tmp / "job.frd"
        frd.write_text("abc")
        self.assertEqual(worker._output_sizes([str(frd), str(self.tmp / "no.dat")]),
                         {"job.frd": 3})


class TestStore(Case):
    def test_reset_and_mark_running(self):
        store = study_db.RunStore(self.tmp / "s.db")
        store.enqueue({"a": 1.0}, signature="S")
        row = store.get(study_db.canonical_hash({"a": 1.0}), "S")
        store.finish(row["run_id"], "done", result_path="x", wall_time=1.0)
        self.assertTrue(store.reset_row(row["run_id"]))
        got = store.get_row(row["run_id"])
        self.assertEqual((got["status"], got["attempt"], got["result_path"],
                          got["finished_at"]), ("pending", 1, None, None))
        got = store.mark_running(row["run_id"], "optimize-doe@1")
        self.assertEqual((got["status"], got["attempt"], got["worker"]),
                         ("running", 2, "optimize-doe@1"))
        store.finish(row["run_id"], "skipped")
        self.assertFalse(store.reset_row(row["run_id"]), "skipped rows stay")
        store.close()


class TestMessages(unittest.TestCase):
    def setUp(self):
        _modules()

    def test_lines(self):
        self.assertEqual(
            result_signature.reuse_text(22, [], 2, resume=True, incomplete=1,
                                        label=True),
            "resuming: reusing 22 finished samples with the same mesh/inputs; "
            "1 incomplete result (re-run); 2 to run")
        self.assertEqual(
            result_signature.reuse_text(0, [], 24, mesh_text="6 mm, order 2",
                                        resume=False, kept_aside=24, label=True),
            "fresh start: re-solving 24 samples (6 mm, order 2); 24 earlier "
            "results kept aside (run.previous); 24 to run")


if __name__ == "__main__":
    unittest.main()
