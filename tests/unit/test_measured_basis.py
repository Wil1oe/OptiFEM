"""T-245 (G-129, G-136): measured memory basis, probe-and-re-plan for the
convergence levels, and Convergence offloaded on its own after an imported
optimization.

Hermetic: no FreeCAD, no solver, no Docker, no SSH. Solves are the T-235/T-238
fake workers; memory comes from fake meminfo files (OPTIFEM_TESTING) or
explicit dicts; the remote is a local folder driven by core.offload and the
optifem-job runner with fake launchers.
"""

import contextlib
import hashlib
import importlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from tests.envguard import fake_meminfo  # noqa: E402
from tests.unit import test_convergence as t238  # noqa: E402
from tests.unit import test_fresh_start_resume as t235  # noqa: E402

GIB = 1024 ** 3
MIB = 1024 ** 2


def _mods():
    global advisor, conv, offload, optifem_job, report, run_study, runner, study_db
    advisor = importlib.import_module("OptiFEM.core.mesh_advisor")
    conv = importlib.import_module("OptiFEM.core.convergence")
    offload = importlib.import_module("OptiFEM.core.offload")
    optifem_job = importlib.import_module("OptiFEM.cli.optifem_job")
    report = importlib.import_module("OptiFEM.core.report")
    run_study = importlib.import_module("OptiFEM.cli.run_study")
    runner = importlib.import_module("OptiFEM.core.runner")
    study_db = importlib.import_module("OptiFEM.core.study_db")


_mods()

TIES = {"contacts": {"pairs": [{"a": "A", "b": "B", "type": "tie"},
                               {"a": "B", "b": "C", "type": "bonded"}]}}
CONTACT = {"contacts": {"pairs": [{"a": "A", "b": "B", "type": "tie"},
                                  {"a": "B", "b": "C", "type": "contact"}]}}
# Evidence T-243 (bent joint, default design, 8 mm order 2, ties, solver-host).
T243 = {"elements": 58047, "nodes": 113562, "order": 2, "contact_type": "ties",
        "peak_rss_bytes": 2886582272, "host": "solver-host"}


def info(available_gb, total_gb):
    return {"available": int(available_gb * GIB), "total": int(total_gb * GIB)}


def sha_tree(root):
    digest = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file():
            digest[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()).hexdigest()
    return digest


# ------------------------------------------------------- measurement records
class TestMeasurementRecords(unittest.TestCase):
    def setUp(self):
        _mods()
        self.tmp = Path(tempfile.mkdtemp(prefix="t245-rec-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def solved_row(self, store, values, elements, nodes, order, peak, job=None,
                   parts=("A", "B", "C")):
        store.enqueue(values)
        row = store.get(study_db.canonical_hash(values))
        variant = study_db.variant_dir(store.path.parent, row)
        (variant / "run").mkdir(parents=True)
        (variant / "job.json").write_text(json.dumps(dict(
            {"mesh": {"size": 8.0, "order": order}}, **(job or TIES))))
        result = variant / "run" / "result.json"
        result.write_text(json.dumps({
            "status": "ok", "contact": True,
            "mesh": {"elements": elements, "nodes": nodes, "mesh_order": order,
                     "mesh_size": 8.0, "part_orders": {part: order for part in parts}},
            "results": {"mass_cad_volumes_mm3": {part: 1.0e5 for part in parts}}}))
        store.finish(row["run_id"], "done", wall_time=12.0, result_path=str(result))
        return row

    def test_record_peak_writes_a_full_measurement_record(self):
        store = study_db.RunStore(self.tmp / "study.db")
        row = self.solved_row(store, {"x": 1.0}, 58047, 113562, 2, 2886582272)
        with mock.patch.dict(os.environ, {"OPTIFEM_HOST_LABEL": "solver-host"}):
            self.assertTrue(runner.record_peak(store, row["run_id"], 2886582272))
        store.close()
        records = study_db.read_measurements(self.tmp / "study.db")
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["peak_rss_bytes"], 2886582272)
        self.assertEqual(record["elements"], 58047)
        self.assertEqual(record["nodes"], 113562)
        self.assertEqual(record["mesh_order"], 2)
        self.assertEqual(record["contact_type"], "ties")
        self.assertEqual(record["parts"], 3)
        self.assertEqual(record["host"], "solver-host")
        self.assertEqual(record["source"], "local")
        # A store written before T-245 has no table: read gives [].
        legacy = self.tmp / "legacy"
        legacy.mkdir()
        study_db.RunStore(legacy / "study.db").close()
        self.assertEqual(study_db.read_measurements(legacy / "study.db"), [])

    def test_contact_types_and_hosts_reach_the_basis(self):
        store = study_db.RunStore(self.tmp / "study.db")
        tie = self.solved_row(store, {"x": 1.0}, 58047, 113562, 2, 2886582272)
        other = self.solved_row(store, {"x": 2.0}, 40000, 80000, 2, 4 * GIB, job=CONTACT)
        for row, peak in ((tie, 2886582272), (other, 4 * GIB)):
            with mock.patch.dict(os.environ, {"OPTIFEM_HOST_LABEL": "solver-host"}):
                runner.record_peak(store, row["run_id"], peak)
        store.close()
        calib = advisor.calibration(self.tmp, TIES)
        self.assertEqual(sorted(calib["memory"]), ["2+contact", "2+ties"])
        entry = calib["memory"]["2+ties"]
        self.assertEqual(entry["hosts"], ["solver-host"])
        self.assertEqual(entry["rows"], 1)
        value, basis = advisor.memory_per_run(58047, 2, calib["memory"], "ties")
        self.assertAlmostEqual(value, 2886582272, delta=2)
        self.assertTrue(basis.startswith("measured: 1 run, order 2, ties"))
        self.assertIn("host solver-host", basis)

    def test_import_back_fills_and_stamps_remote_measurements(self):
        """A result zip's stores keep their measurements on import: records
        written on the remote get source 'offload <job>'; a pre-T-245 store
        is back-filled from its runs table and run folders."""
        work = self.tmp / "imported"
        store = study_db.RunStore(work / "doe" / "study.db")
        row = self.solved_row(store, {"x": 1.0}, 58047, 113562, 2, 2886582272)
        study_db_mod = importlib.import_module("OptiFEM.core.db")
        study_db_mod.record_peak_rss(store.connection, row["run_id"], 2886582272)
        store.close()
        self.assertEqual(study_db.read_measurements(work / "doe" / "study.db"), [])
        count = offload.stamp_imported_measurements(
            work, {"job_id": "job-1", "remote": {}}, {"id": "job-1"}, TIES)
        self.assertEqual(count, 1)
        record = study_db.read_measurements(work / "doe" / "study.db")[0]
        self.assertEqual(record["source"], "offload job-1")
        self.assertEqual(record["contact_type"], "ties")
        self.assertIn("offload job-1", record["host"])


# ------------------------------------------------------------ basis selection
class TestBasisSelection(unittest.TestCase):
    def setUp(self):
        _mods()

    def test_contact_kind(self):
        self.assertEqual(advisor.contact_kind({}), "none")
        self.assertEqual(advisor.contact_kind({"contacts": {"pairs": []}}), "none")
        self.assertEqual(advisor.contact_kind(TIES), "ties")
        self.assertEqual(advisor.contact_kind(CONTACT), "contact")
        untyped = {"contacts": {"pairs": [{"a": "A", "b": "B"}]}}
        self.assertEqual(advisor.contact_kind(untyped), "contact")
        self.assertEqual(advisor.memory_key(2, "ties"), "2+ties")
        self.assertEqual(advisor.memory_key(2, True), "2+contact")
        self.assertEqual(advisor.memory_key(1, False), "1")

    def test_same_order_and_contact_type_first_then_the_default(self):
        rows = [dict(T243),
                {"elements": 50000, "order": 2, "contact_type": "contact",
                 "peak_rss_bytes": 9 * GIB},
                {"elements": 50000, "order": 1, "contact_type": "ties",
                 "peak_rss_bytes": 1 * GIB}]
        mem = advisor.memory_calibration(rows)
        value, basis = advisor.memory_per_run(58047, 2, mem, "ties")
        self.assertAlmostEqual(value, T243["peak_rss_bytes"], delta=2)
        self.assertTrue(basis.startswith("measured"))
        # Another order or contact type is never borrowed: the default.
        none_value, none_basis = advisor.memory_per_run(58047, 2, mem, "none")
        self.assertIn(advisor.DEFAULT_LABEL, none_basis)
        self.assertEqual(none_value, int(round(
            advisor.DEFAULT_BASE_BYTES + 58047 * advisor.DEFAULT_BYTES_PER_ELEMENT[2])))
        self.assertEqual(advisor.basis_label({"memory": mem}, 2, "ties"),
                         "measured: 1 run, order 2, ties")
        self.assertEqual(advisor.basis_label({"memory": mem}, 2, "none"),
                         advisor.DEFAULT_LABEL)
        self.assertEqual(advisor.basis_label(None, 2, "ties"), advisor.DEFAULT_LABEL)

    def test_g129_default_overestimates_the_tied_order2_point(self):
        default = advisor.memory_per_run(58047, 2, None, "ties")[0]
        self.assertGreater(default / T243["peak_rss_bytes"], 2.0)


# ----------------------------------------------------------------- the fits
class TestFits(unittest.TestCase):
    def setUp(self):
        _mods()

    def test_one_point_superlinear_rule_with_margin(self):
        mem = advisor.memory_calibration([dict(T243)])
        entry = mem["2+ties"]
        self.assertEqual(entry["rule"], "single")
        self.assertEqual(entry["exponent"], 1.2)
        self.assertEqual(entry["margin"], 1.15)
        base = advisor.DEFAULT_BASE_BYTES
        variable = T243["peak_rss_bytes"] - base
        for ratio in (2.2, 4.84):
            value, basis = advisor.memory_per_run(58047 * ratio, 2, mem, "ties")
            self.assertAlmostEqual(value, 1.15 * (base + variable * ratio ** 1.2),
                                   delta=2)
            self.assertIn("(elements ratio)^1.2", basis)
            self.assertIn("15% margin", basis)
            lower = advisor.memory_lower_bound(58047 * ratio, 2, mem, "ties")
            self.assertAlmostEqual(lower, base + variable * ratio, delta=2)
            self.assertLess(lower, value)
        # Never floored at the default (G-129: the default is ~3x too high).
        far = advisor.memory_per_run(58047 * 4.84, 2, mem, "ties")[0]
        self.assertLess(far, advisor.memory_per_run(58047 * 4.84, 2, None, "ties")[0])

    def test_two_points_fit_a_power_law_exponent_at_least_one(self):
        base = 300 * MIB
        rows = [{"elements": n, "order": 2, "contact_type": "ties",
                 "peak_rss_bytes": base + 40000.0 * n ** 1.1} for n in (50000, 110000)]
        mem = advisor.memory_calibration(rows)
        entry = mem["2+ties"]
        self.assertEqual(entry["rule"], "fit")
        self.assertEqual(entry["margin"], 1.0)
        self.assertEqual(entry["meshes"], 2)
        self.assertGreaterEqual(entry["exponent"], 1.0)
        value = advisor.memory_per_run(242000, 2, mem, "ties")[0]
        truth = base + 40000.0 * 242000 ** 1.1
        self.assertGreater(value, 0.9 * truth)

    def test_three_points_and_a_sublinear_set_is_clamped_to_exponent_one(self):
        rows = [{"elements": n, "order": 2, "contact_type": "ties",
                 "peak_rss_bytes": 1 * GIB + 2000.0 * n ** 0.8}
                for n in (40000, 80000, 160000)]
        mem = advisor.memory_calibration(rows)
        entry = mem["2+ties"]
        self.assertEqual(entry["meshes"], 3)
        self.assertEqual(entry["exponent"], 1.0)
        ref = entry["ref_peak_bytes"]
        xbase = entry["extrapolation_base_bytes"]
        value = advisor.memory_per_run(320000, 2, mem, "ties")[0]
        self.assertGreaterEqual(value, int(xbase + (ref - xbase) * 2.0) - 2)

    def test_two_targets_at_one_level_are_one_mesh(self):
        rows = [dict(T243), dict(T243, elements=61000, peak_rss_bytes=3.0e9)]
        entry = advisor.memory_calibration(rows)["2+ties"]
        self.assertEqual(entry["meshes"], 1)
        self.assertEqual(entry["rule"], "single")
        self.assertEqual(entry["ref_peak_bytes"], 3.0e9)


# ------------------------------------------------- probe-and-re-plan (plan)
class TestReplanPlan(unittest.TestCase):
    """The T-245 bent-joint numbers on a 15 GB budget, k from an order-1
    calibration (no order-2 measurement in the study yet)."""

    def setUp(self):
        _mods()
        self.calib = {"k": 6.0, "size": 7.5, "order": 1, "elements": 90136.0,
                      "wall_time_s": 120.0, "volume_mm3": 6.1e6, "rows": 1,
                      "memory": advisor.memory_calibration(
                          [{"elements": 69382, "order": 1, "contact_type": "ties",
                            "peak_rss_bytes": 600 * MIB}])}
        self.info = info(18.0, 20.0)  # budget 15 GB after the 3 GB reserve

    def test_default_basis_defers_finer_levels_instead_of_refusing(self):
        plan = advisor.convergence_plan(8.0, 2, ratio=1.3, levels=3, targets=2,
                                        workers=1, calib=self.calib, info=self.info,
                                        contact="ties")
        self.assertTrue(plan["ok"])
        self.assertFalse(plan["ratio_limited"])
        self.assertEqual(plan["ratio"], 1.3)
        self.assertEqual(plan["basis_label"], advisor.DEFAULT_LABEL)
        statuses = [level["status"] for level in plan["levels"]]
        self.assertEqual(statuses[0], "admit")
        self.assertIn("defer", statuses)
        self.assertIn("deferred: re-planned after L1 is measured",
                      " ".join(level["decision"] for level in plan["levels"]))
        self.assertIn("probe-and-re-plan", plan["replan_note"])
        lines = advisor.convergence_plan_lines(plan)
        self.assertIn("memory basis: default (no measurement yet)", lines)
        self.assertTrue(any(line.startswith("probe-and-re-plan") for line in lines))
        self.assertTrue(any("default" in line for line in lines if line.startswith("L2")))

    def test_after_the_first_level_the_measurement_decides(self):
        sizes = advisor.convergence_sizes(8.0, 1.3, 3)
        measured = dict(self.calib, memory=advisor.memory_calibration(
            [dict(T243, elements=71702)]))
        after = advisor.convergence_replan(sizes, 2, 1, targets=2, workers=1,
                                           calib=measured, info=self.info,
                                           contact="ties")
        self.assertTrue(after["ok"], after["message"])
        self.assertEqual([level["status"] for level in after["levels"]],
                         ["done", "admit", "defer"])
        self.assertEqual(after["basis_label"], "measured: 1 run, order 2, ties")
        self.assertIn("re-planned after L2 is measured", after["levels"][2]["decision"])

    def test_next_level_refused_with_the_measured_numbers(self):
        sizes = advisor.convergence_sizes(8.0, 1.5, 3)
        measured = dict(self.calib, memory=advisor.memory_calibration(
            [dict(T243, elements=71702)]))
        after = advisor.convergence_replan(sizes, 2, 1, targets=2, workers=1,
                                           calib=measured, info=info(14.0, 16.0),
                                           contact="ties")
        self.assertFalse(after["ok"])
        self.assertIn("L2 (5.33333 mm) refused before it starts", after["message"])
        self.assertIn("measured: 1 run, order 2, ties", after["message"])
        self.assertEqual(after["levels"][2]["status"], "refuse")
        self.assertIn("even the lower bound", after["levels"][2]["decision"])

    def test_measured_basis_still_lowers_the_ratio_when_the_finest_cannot_fit(self):
        measured = dict(self.calib, memory=advisor.memory_calibration(
            [dict(T243, elements=71702)]))
        plan = advisor.convergence_plan(8.0, 2, ratio=1.5, levels=3, targets=2,
                                        workers=1, calib=measured, info=self.info,
                                        contact="ties")
        self.assertTrue(plan["ratio_limited"] or plan["refuse"])
        if plan["ok"]:
            self.assertNotEqual(plan["levels"][-1]["status"], "refuse")


# ----------------------------------------- probe-and-re-plan (converge stage)
_WRITE_LEVEL = t238.write_level


def add_doe_volumes(workdir, volume=50000.0):
    """The real worker records the CAD volume of every part in result.json."""
    for path in Path(workdir).glob("doe/variants/*/run/result.json"):
        payload = json.loads(path.read_text())
        payload.setdefault("results", {})["mass_cad_volumes_mm3"] = {"Block": volume}
        path.write_text(json.dumps(payload))


def write_level_with_volume(variant, size, order=1, volume=50000.0):
    _WRITE_LEVEL(variant, size, order)
    path = Path(variant) / "run" / "result.json"
    payload = json.loads(path.read_text())
    payload["results"]["mass_cad_volumes_mm3"] = {"Block": volume}
    payload["mesh"]["nodes"] = payload["mesh"]["elements"] * 2
    path.write_text(json.dumps(payload))


class ReplanStageCase(t238.ConvergeCase):
    def setUp(self):
        super().setUp()
        add_doe_volumes(self.workdir)

    def converge_with(self, peak_of_size, available_gb, total_gb):
        launched = []

        def fake_run_one(command, job_path, variant_dir, timeout, guard=None,
                         registry=None, stub=False):
            job = json.loads((Path(variant_dir) / "job.json").read_text())
            size = float(job["mesh"]["size"])
            launched.append(size)
            write_level_with_volume(variant_dir, size)
            return {"returncode": 0, "timed_out": False, "wall_time": 2.0,
                    "peak_rss": int(peak_of_size(size)), "log": "", "oom": False}

        core_runner = importlib.import_module("OptiFEM.core.runner")
        saved = dict(run_study._MEMORY)
        stopped = None
        log = ""
        try:
            with fake_meminfo(available_gb, total_gb), \
                    mock.patch.object(core_runner, "_run_one", side_effect=fake_run_one), \
                    mock.patch.object(core_runner, "cli_command", return_value=["x"]), \
                    mock.patch.object(core_runner, "cli_path", return_value="x"):
                try:
                    _code, log = t235.quiet(run_study.converge_study, self.study_path,
                                            self.workdir, workers=2)
                except SystemExit as exc:
                    stopped = str(exc)
        finally:
            run_study._MEMORY.clear()
            run_study._MEMORY.update(saved)
        path = self.workdir / "convergence.json"
        payload = json.loads(path.read_text()) if path.is_file() else None
        return {"launched": launched, "stopped": stopped, "payload": payload, "log": log}


class TestReplanStage(ReplanStageCase):
    def test_finer_level_refused_before_it_starts(self):
        """L1 (the probe) measures 3 GB at 781 elements; on a 11.6 GB budget
        L2 (~2,600 elements) is refused from that measurement before any of
        its runs starts, and L3 never starts."""
        out = self.converge_with(lambda size: 3 * GIB, 14.0, 16.0)
        self.assertIsNone(out["stopped"], out["log"])
        self.assertEqual(out["launched"], [8.0, 8.0])
        self.assertIn("convergence: re-plan:", out["log"])
        self.assertIn("refused before it starts", out["log"])
        self.assertIn("measured: 2 runs, order 1", out["log"])
        levels = out["payload"]["levels"]
        self.assertEqual([level["status"] for level in levels],
                         ["done", "refused", "refused"])
        self.assertIn("refused before it starts", levels[1]["reason"])
        self.assertIn("not started", levels[2]["reason"])
        self.assertEqual(out["payload"]["overall"]["verdict"], "inconclusive")
        records = study_db.read_measurements(
            self.workdir / "convergence" / "L1-8mm" / "study.db")
        self.assertEqual(len(records), 2)
        self.assertEqual({record["mesh_order"] for record in records}, {1})
        self.assertFalse((self.workdir / "convergence" / "L2-5.333mm"
                          / "variants").exists())

    def test_hopeless_finest_level_stops_before_the_next(self):
        """L2 alone would fit, but L3 cannot fit even at its lower bound: L2
        is not solved for nothing; the message names a ratio that may fit."""
        out = self.converge_with(lambda size: 3 * GIB, 20.0, 24.0)
        self.assertEqual(out["launched"], [8.0, 8.0])
        levels = out["payload"]["levels"]
        self.assertEqual(levels[1]["status"], "refused")
        self.assertIn("cannot fit on the measured basis", levels[1]["reason"])
        self.assertIn("--converge-ratio", levels[1]["reason"])

    def test_every_level_runs_when_the_measurements_fit(self):
        out = self.converge_with(lambda size: 200 * MIB + 50000 * 4000 / size ** 3,
                                 48.0, 64.0)
        self.assertEqual(len(out["launched"]), 6)
        self.assertEqual([level["status"] for level in out["payload"]["levels"]],
                         ["done"] * 3)
        self.assertIn("(measured: 2 runs, order 1): admitted", out["log"])


# ------------------------------------------------------------ G-136 offload
class OffloadConvergeCase(t238.ConvergeCase):
    def setUp(self):
        super().setUp()
        _mods()
        add_doe_volumes(self.workdir)
        (self.study_path.parent / "materials.csv").write_text(t238.TABLE)
        study = self.study()
        study["materials_file"] = "materials.csv"
        for part in study["parts"]:
            part["material"] = "Bamboo_Moso"
        self.study_path.write_text(json.dumps(study))
        # A measurement record of the local optimization travels in the seed.
        store = study_db.RunStore(self.workdir / "doe" / "study.db")
        row = store.rows()[0]
        study_db.record_measurement(store.connection, {
            "run_id": row["run_id"], "elements": 781, "mesh_order": 1,
            "contact_type": "none", "peak_rss_bytes": 300 * MIB, "host": "laptop",
            "source": "local"})
        store.close()

    def settings(self):
        return {"workers": 1, "threads_per_worker": 1, "samples": 6, "seed": 0,
                "timeout_s": 600, "mesh": {"size": 8.0, "order": 1}}

    def build(self, token="tokc", **kwargs):
        return offload.build_package(self.study_path, ["converge"], self.settings(),
                                     out_dir=self.tmp / "out", token=token, now=1.0e9,
                                     converge_source=kwargs.pop("source", self.workdir),
                                     **kwargs)


class TestConvergePackage(OffloadConvergeCase):
    def test_refused_without_the_local_working_folder(self):
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.build_package(self.study_path, ["converge"], self.settings(),
                                  out_dir=self.tmp / "out", token="x")
        self.assertIn("--converge-source", str(ctx.exception))
        empty = self.tmp / "empty"
        empty.mkdir()
        with self.assertRaises(offload.OffloadError) as ctx:
            self.build(source=empty)
        self.assertIn("no optimization.json", str(ctx.exception))
        (self.workdir / "convergence.json").write_text("{}")
        with self.assertRaises(offload.OffloadError) as ctx:
            self.build()
        self.assertIn("already holds convergence results for the same plan", str(ctx.exception))

    def test_package_carries_the_optimization_stores_and_measurements(self):
        before = sha_tree(self.workdir)
        built = self.build()
        self.assertEqual(sha_tree(self.workdir), before)  # source never written
        job = built["job"]
        self.assertEqual(job["seed"]["source_workdir"], str(self.workdir.resolve()))
        self.assertEqual(job["seed"]["measurement_records"], 1)
        self.assertIn("doe/study.db", job["seed"]["stores"])
        args = job["stages"][0]["args"]
        self.assertEqual(job["stages"][0]["stage"], "converge")
        self.assertEqual(args[args.index("--converge-seed") + 1], "auto")
        self.assertIn("convergence (seeded from run)", built["line"])
        with zipfile.ZipFile(built["path"]) as archive:
            names = set(archive.namelist())
            optimization = json.loads(archive.read("seed/work/optimization.json"))
            snapshot = self.tmp / "snap.db"
            snapshot.write_bytes(archive.read("seed/work/doe/study.db"))
        self.assertEqual(optimization["chosen"]["values"], self.VALUES[2])
        digest = study_db.canonical_hash(self.VALUES[2])[:16]
        self.assertIn("seed/work/doe/variants/%s/run/result.json" % digest, names)
        self.assertIn("seed/work/doe/variants/%s/job.json" % digest, names)
        self.assertFalse([name for name in names if name.endswith((".frd", ".msh"))])
        self.assertEqual(len(study_db.read_measurements(snapshot)), 1)

    def test_remote_converge_plan_only(self):
        built = self.build()
        package = self.tmp / "remote" / "package"
        job = offload.unpack_package(built["path"], package)
        with fake_meminfo(18.0, 20.0):
            plan = offload.resource_plan(job, package / job["study_file"], cores=12,
                                         info=advisor.meminfo())
        stage = plan["stages"][0]
        self.assertEqual(stage["phase"], "converge")
        self.assertFalse(stage["refuse"])
        text = "\n".join(stage["lines"])
        self.assertIn("L1", text)
        self.assertIn("L3", text)
        self.assertIn("memory basis:", text)
        self.assertIn("probe-and-re-plan", text)
        self.assertEqual([level["size"] for level in
                          stage["convergence_plan"]["levels"]],
                         [8.0, 5.333333, 3.555556])
        # Planning wrote nothing beside the package.
        self.assertFalse((package / "seed" / "work" / "convergence").exists())


class TestConvergeRoundTrip(OffloadConvergeCase):
    def remote_run(self, built):
        """The remote: unpack, seed the empty work folder, run converge with
        the fake worker, write the result zip (optifem-job's own code)."""
        job_dir = self.tmp / "data" / "tokc"
        p = optifem_job.paths(job_dir)
        job = offload.unpack_package(built["path"], p["package"])
        p["meta"].mkdir(parents=True, exist_ok=True)
        remote_study = p["package"] / job["study_file"]
        work = p["work"]
        work.mkdir(parents=True)
        copied = t235.quiet(run_study.apply_converge_seed, "auto", work, remote_study)[0]
        self.assertGreater(copied, 3)
        saved = (self.study_path, self.workdir)
        self.study_path, self.workdir = remote_study, work
        try:
            with mock.patch.dict(os.environ, {"OPTIFEM_HOST_LABEL": "media-test"}), \
                    mock.patch.object(t238, "write_level", write_level_with_volume):
                out = self.converge()
        finally:
            self.study_path, self.workdir = saved
        self.assertIsNone(out["stopped"], out["log"])
        state = optifem_job.Runner(job_dir).new_state(job, built["sha256"],
                                                      built["bytes"])
        state.update(state="completed")
        state["stages"][0]["state"] = "done"
        result = offload.write_results(job_dir, state)
        return Path(result["path"]), job_dir

    def test_results_come_back_into_the_same_working_folder(self):
        built = self.build()
        zip_path, job_dir = self.remote_run(built)
        result = offload.import_results(zip_path, study_path=self.study_path)
        self.assertEqual(result["mode"], "converge-into")
        self.assertEqual(Path(result["dest"]), self.workdir.resolve())
        payload = json.loads((self.workdir / "convergence.json").read_text())
        self.assertEqual(payload["overall"]["verdict"], "singular-only")
        self.assertNotIn(str(job_dir), (self.workdir / "convergence.json").read_text())
        levels = sorted((self.workdir / "convergence").iterdir())
        self.assertEqual(len(levels), 3)
        records = study_db.read_measurements(levels[0] / "study.db")
        self.assertEqual(len(records), 2)
        self.assertEqual({record["host"] for record in records}, {"media-test"})
        self.assertEqual({record["source"] for record in records},
                         {"offload %s" % built["job"]["id"]})
        rows = study_db.read_rows(levels[0] / "study.db")
        self.assertTrue(all(row["result_path"].startswith(str(self.workdir.resolve()))
                            for row in rows))
        meta = self.workdir / "offload" / "converge-tokc"
        self.assertTrue((meta / "import.json").is_file())
        self.assertTrue((meta / "manifest.json").is_file())
        self.assertIn("convergence.json and convergence/ into",
                      (self.workdir / "run.log").read_text())
        self.assertIn("Imported convergence into", offload.import_text(result))
        # The measured basis of the folder now includes the remote levels.
        calib = run_study._memory_calibration(self.workdir, self.study())
        self.assertIn("media-test", calib["memory"]["1"]["hosts"])
        # The local report's Convergence section reads them.
        optimization = json.loads((self.workdir / "optimization.json").read_text())
        found = report.load_convergence(self.tmp / "no-export",
                                        {"workdir": str(self.workdir)}, optimization)
        self.assertFalse(found["stale"])
        model = report.build_report_model(t238.report_data(found["payload"]), [])
        self.assertIn(report.CONVERGENCE_SECTION,
                      [section["heading"] for section in model["sections"]])
        # Never overwritten.
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.import_results(zip_path, study_path=self.study_path)
        self.assertIn("never overwritten", str(ctx.exception))

    def test_changed_optimization_is_refused(self):
        built = self.build()
        zip_path, _job_dir = self.remote_run(built)
        path = self.workdir / "optimization.json"
        path.write_text(path.read_text() + " ")
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.import_results(zip_path, study_path=self.study_path)
        self.assertIn("changed since the package was built", str(ctx.exception))
        self.assertFalse((self.workdir / "convergence.json").exists())

    def test_cli_package_and_converge_plan_only_with_the_seed(self):
        out = self.tmp / "pkg"
        out.mkdir()
        code, text = t235.quiet(run_study.main, [
            "--study", str(self.study_path), "--offload-export", str(out) + "/",
            "--offload-stages", "converge", "--converge-source", str(self.workdir),
            "--offload-workers", "1"])
        self.assertEqual(code, 0, text)
        self.assertIn("convergence (seeded from run)", text)
        built = next(out.glob("optifem-job-*.zip"))
        package = self.tmp / "remote2" / "package"
        job = offload.unpack_package(built, package)
        work = self.tmp / "remote2" / "work"
        with fake_meminfo():
            code, text = t235.quiet(run_study.main, [
                "--study", str(package / job["study_file"]), "--workdir", str(work),
                "--converge", "--plan-only", "--converge-seed", "auto"])
        self.assertEqual(code, 0, text)
        self.assertIn("seeded", text)
        self.assertIn("memory basis:", text)
        self.assertIn("probe-and-re-plan", text)
        self.assertFalse((work / "convergence").exists())


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------- Run tab: Convergence + SSH
def _gui_case():
    from tests.unit import test_offload_ssh_gui as t240

    class TestConvergenceOffloadGui(t240.TestOffloadSSHGui):
        """The T-240 Run-tab harness (fake launcher, temp settings file);
        only the test below runs here."""

        def test_convergence_offload_carries_the_working_folder(self):
            widget = self.ssh_widget()
            widget.mode_buttons["convergence"].setChecked(True)
            self.assertIsNone(widget.start())
            self.assertIn("Offload refused", widget.status_label.text())
            self.assertIn("--converge-source", widget.status_label.toolTip()
                          + widget.failure_label.text())
            Path(widget.workdir).mkdir(parents=True, exist_ok=True)
            (Path(widget.workdir) / "optimization.json").write_text(json.dumps(
                {"chosen": {"values": {"x": 1.0}}}))
            widget.state = "idle"
            pid = widget.start()
            self.assertEqual(pid, self.poller_pid)
            _study, _run_dir, args = self.launches[-1]
            self.assertEqual(args[args.index("--offload-stages") + 1], "converge")
            self.assertEqual(args[args.index("--converge-source") + 1],
                             str(widget.workdir))

    for name in dir(t240.TestOffloadSSHGui):
        if name.startswith("test_"):
            setattr(TestConvergenceOffloadGui, name, None)
    return TestConvergenceOffloadGui


TestConvergenceOffloadGui = _gui_case()
