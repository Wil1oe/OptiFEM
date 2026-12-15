"""T-231 (G-112): the memory guard never admits a run without a basis.

Fakes only: explicit meminfo dicts / a fake meminfo file, synthetic
calibrations and a python stub instead of the FreeCAD worker. No FreeCAD, no
worker and no ccx start here.
"""

import json
import os
import shutil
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

from OptiFEM.core import mesh_advisor as advisor  # noqa: E402
from OptiFEM.core import runner  # noqa: E402
from OptiFEM.core import study_db  # noqa: E402
from runner.childcmd import python_child  # noqa: E402

GIB = 1024 ** 3
KB = 1024
FIXTURE = ROOT / "tests" / "fixtures" / "study_small"

# Evidence T-230 (smoke/o2-3mm-harness-fixed and smoke/o1-3mm), bamboo joint:
# order 2 + contact at 3 mm, RSS when the watchdog killed the two runs.
T230_O2_CONTACT = ((91646, 8883146752), (57338, 4397735936))
T230_O1_CONTACT = ((91646, 1271820288), (57338, 830689280))
BAMBOO_VOLUME = 244527.974244 + 261993.228193   # mm3, the larger variant
BAMBOO_STUDY = {"mesh": {"size": 3.0, "order": 2},
                "contacts": {"pairs": [{"a": "Body", "b": "Body001",
                                        "type": "contact"}]}}


def info(available_gb, total_gb=15.0):
    return {"total": int(total_gb * GIB), "available": int(available_gb * GIB)}


def order1_calibration(memory=None):
    """What an order-1 pilot of the bamboo joint leaves behind: k and V, and
    a memory basis for order 1 with contact only."""
    return {"k": 91646 * 27.0 / BAMBOO_VOLUME, "size": 3.0, "order": 1,
            "elements": 91646.0, "nodes": 19660.0, "wall_time_s": 180.0,
            "volume_mm3": BAMBOO_VOLUME, "rows": 2, "source": "synthetic",
            "memory": memory if memory is not None else advisor.memory_calibration(
                [{"elements": n, "order": 1, "contact": True, "peak_rss_bytes": peak}
                 for n, peak in T230_O1_CONTACT])}


class TestDefaults(unittest.TestCase):
    def test_defaults_cover_the_t230_peaks_with_the_safety_factor(self):
        self.assertGreaterEqual(advisor.DEFAULT_SAFETY_FACTOR, 1.25)
        for elements, peak in T230_O2_CONTACT:
            value, basis = advisor.memory_per_run(elements, 2, None, contact=True)
            self.assertGreaterEqual(value, 1.25 * peak, (elements, value, peak))
            self.assertIn("default (no measurement yet)", basis)
        for elements, peak in T230_O1_CONTACT:
            value, _ = advisor.memory_per_run(elements, 1, None, contact=True)
            self.assertGreaterEqual(value, 1.25 * peak)
        # ~9 GB measured at 3 mm -> the default projects more than 10 GB.
        self.assertGreater(advisor.memory_per_run(91646, 2, None, True)[0], 10 * GIB)

    def test_derivation_is_the_documented_one(self):
        elements, peak = T230_O2_CONTACT[0]
        derived_kb = (peak - advisor.DEFAULT_BASE_BYTES) / elements / KB
        self.assertLessEqual(derived_kb, advisor.MEASURED_KB_PER_ELEMENT[2])
        self.assertLess(advisor.MEASURED_KB_PER_ELEMENT[2] - derived_kb, 2.0)
        for order in (1, 2):
            self.assertEqual(
                advisor.DEFAULT_BYTES_PER_ELEMENT[order],
                advisor.MEASURED_KB_PER_ELEMENT[order] * KB
                * advisor.DEFAULT_SAFETY_FACTOR)
            self.assertGreaterEqual(advisor.default_bytes_per_element(order, True),
                                    advisor.default_bytes_per_element(order, False))

    def test_default_k_overestimates_the_measured_meshes(self):
        for elements, size, volume in ((91646, 3.0, BAMBOO_VOLUME),
                                       (5399, 8.0, BAMBOO_VOLUME),
                                       (57338, 3.0, 312229.074424),
                                       (3941, 8.0, 312229.074424)):
            got, basis = advisor.estimate_elements(size, None, volume)
            self.assertGreaterEqual(got, elements)
            self.assertIn("default k", basis)

    def test_no_watchdog_only_admission_left_in_the_source(self):
        for name in ("core/mesh_advisor.py", "core/runner.py", "cli/run_study.py"):
            text = (ROOT / "Mod" / "OptiFEM" / name).read_text(encoding="utf-8")
            self.assertNotIn("runtime watchdog only", text, name)


class TestNoBlindAdmission(unittest.TestCase):
    """Order 2 at 3 mm, 2 workers, fake 15 GB machine with 8 GB available."""

    MACHINE = info(8.0)

    def assert_not_admitted_at_two(self, plan):
        self.assertTrue(plan["available"])
        self.assertTrue(plan["no_basis"])
        self.assertEqual(plan["memory_source"], "default")
        self.assertLess(plan["workers"], 2)
        if plan["refuse"]:
            self.assertEqual(plan["workers"], 0)
            self.assertIn("try >= %g mm" % plan["fit_size_mm"], plan["message"])
            self.assertGreater(plan["fit_size_mm"], 3.0)
        else:
            self.assertEqual(plan["workers"], 1)
            self.assertTrue(plan["reduced"])

    def test_no_run_at_all_volume_from_the_model(self):
        plan = advisor.memory_plan(3.0, 2, 2, calib=None, volume_mm3=BAMBOO_VOLUME,
                                   info=self.MACHINE, contact=True)
        self.assert_not_admitted_at_two(plan)
        self.assertIn("default k", plan["elements_basis"])
        self.assertGreater(plan["per_run_bytes"], T230_O2_CONTACT[0][1])

    def test_order1_pilot_exists_but_no_order2_basis(self):
        calib = order1_calibration()
        self.assertTrue(advisor.has_memory_basis(calib, 1, True))
        self.assertFalse(advisor.has_memory_basis(calib, 2, True))
        plan = advisor.memory_plan(3.0, 2, 2, calib=calib, info=self.MACHINE,
                                   contact=True)
        self.assert_not_admitted_at_two(plan)
        # k from the pilot: ~91.6k elements, more than the 8.9 GB measured.
        self.assertAlmostEqual(plan["elements"], 91646, delta=5)
        self.assertGreater(plan["per_run_bytes"], T230_O2_CONTACT[0][1])
        self.assertTrue(plan["refuse"])
        # The size it names really fits one run on this machine.
        fit = advisor.memory_plan(plan["fit_size_mm"], 2, 1, calib=calib,
                                  info=self.MACHINE, contact=True)
        self.assertFalse(fit["refuse"])
        self.assertEqual(fit["workers"], 1)

    def test_runner_guard_refuses_and_never_returns_two(self):
        calib = order1_calibration()
        with self.assertRaises(runner.RunnerMemoryError) as ctx:
            runner.memory_guard(BAMBOO_STUDY, 2, calib=calib, info=self.MACHINE)
        self.assertIn("try >=", str(ctx.exception))
        self.assertIn("default (no measurement yet), order 2 with contact",
                      str(ctx.exception))
        # No calibration: the volume callback is what the guard estimates from.
        with self.assertRaises(runner.RunnerMemoryError):
            runner.memory_guard(BAMBOO_STUDY, 2, info=self.MACHINE,
                                volume_fn=lambda: BAMBOO_VOLUME)

    def test_one_fits_two_do_not_reduced_to_one_with_probe(self):
        calib = order1_calibration()
        per_run = advisor.memory_per_run(91646, 2, calib["memory"], True)[0]
        machine = info((1.5 * per_run + advisor.reserve_bytes(64 * GIB)) / GIB, 64.0)
        workers, plan = runner.memory_guard(BAMBOO_STUDY, 2, calib=calib, info=machine)
        self.assertEqual(workers, 1)
        self.assertTrue(plan["reduced"])
        self.assertTrue(plan["probe"])
        self.assertIn("workers reduced 2 -> 1", plan["message"])

    def test_roomy_machine_still_probes_first(self):
        workers, plan = runner.memory_guard(
            BAMBOO_STUDY, 2, calib=order1_calibration(), info=info(200.0, 256.0))
        self.assertEqual(workers, 2)          # the pool size the budget allows
        self.assertTrue(plan["probe"])        # but the first sample runs alone
        self.assertIn("first sample runs alone as a probe", plan["message"])

    def test_no_volume_admits_one_worker_and_says_so(self):
        for machine in (self.MACHINE, info(200.0, 256.0)):
            plan = advisor.memory_plan(3.0, 2, 4, calib=None, info=machine,
                                       contact=True)
            self.assertEqual(plan["workers"], 1)
            self.assertTrue(plan["reduced"])
            self.assertFalse(plan["refuse"])
            self.assertIn("no geometry volume", plan["message"])
            self.assertIn("admitting 1 worker at a time (4 requested)",
                          plan["message"])
        workers, plan = runner.memory_guard(BAMBOO_STUDY, 4, info=self.MACHINE,
                                            volume_fn=lambda: None)
        self.assertEqual(workers, 1)
        workers, _plan = runner.memory_guard(BAMBOO_STUDY, 1, info=self.MACHINE)
        self.assertEqual(workers, 1)

    def test_declared_study_volume_is_used(self):
        study = dict(BAMBOO_STUDY, parts=[{"name": "Body", "volume_mm3": 244527.97},
                                          {"name": "Body001", "volume_mm3": 261993.23}])
        calls = []
        with self.assertRaises(runner.RunnerMemoryError):
            runner.memory_guard(study, 2, info=self.MACHINE,
                                volume_fn=lambda: calls.append(1))
        self.assertEqual(calls, [])           # the model is not opened needlessly

    def test_no_meminfo_and_no_basis_is_one_worker(self):
        plan = advisor.memory_plan(3.0, 2, 3, calib=order1_calibration(),
                                   info={}, contact=True)
        # info={} -> no MemAvailable reading at all.
        self.assertFalse(plan["available"])
        self.assertEqual(plan["workers"], 1)
        self.assertIn("no /proc/meminfo", plan["message"])


class TestCalibrationKeys(unittest.TestCase):
    ROWS = [
        {"elements": 50000, "order": 1, "contact": False, "peak_rss_bytes": 1.0 * GIB},
        {"elements": 50000, "order": 1, "contact": True, "peak_rss_bytes": 1.5 * GIB},
        {"elements": 50000, "order": 2, "contact": False, "peak_rss_bytes": 3.0 * GIB},
        {"elements": 50000, "order": 2, "contact": True, "peak_rss_bytes": 5.0 * GIB},
    ]

    def test_one_basis_per_order_and_contact(self):
        mem = advisor.memory_calibration(self.ROWS)
        self.assertEqual(sorted(mem), ["1", "1+contact", "2", "2+contact"])
        self.assertEqual(advisor.memory_key(2, True), "2+contact")
        expect = {(1, False): 1.0, (1, True): 1.5, (2, False): 3.0, (2, True): 5.0}
        for (order, contact), gib in expect.items():
            value, basis = advisor.memory_per_run(50000, order, mem, contact=contact)
            self.assertAlmostEqual(value / GIB, gib, places=3)
            self.assertTrue(basis.startswith("measured"))
            self.assertEqual(mem[advisor.memory_key(order, contact)]["contact"], contact)

    def test_a_basis_of_another_combination_is_not_borrowed(self):
        mem = advisor.memory_calibration(self.ROWS[:2])       # order 1 only
        for contact in (False, True):
            value, basis = advisor.memory_per_run(50000, 2, mem, contact=contact)
            self.assertIn("default (no measurement yet)", basis)
            self.assertEqual(value, int(round(
                advisor.DEFAULT_BASE_BYTES + 50000 * advisor.DEFAULT_BYTES_PER_ELEMENT[2])))
        mem = advisor.memory_calibration([self.ROWS[0]])       # no-contact only
        self.assertIn("default", advisor.memory_per_run(50000, 1, mem, contact=True)[1])
        self.assertIn("measured", advisor.memory_per_run(50000, 1, mem, contact=False)[1])

    def test_measured_basis_is_preferred_and_admits_normally(self):
        mem = advisor.memory_calibration(self.ROWS)
        calib = dict(order1_calibration(memory=mem))
        plan = advisor.memory_plan(3.0, 2, 2, calib=calib, info=info(64.0, 128.0),
                                   contact=True)
        self.assertFalse(plan["no_basis"])
        self.assertFalse(plan["probe"])
        self.assertEqual(plan["memory_source"], "measured")
        self.assertEqual(plan["workers"], 2)
        self.assertNotIn("probe", plan["message"])

    def test_json_round_trip_keeps_the_keys(self):
        mem = json.loads(json.dumps(advisor.memory_calibration(self.ROWS)))
        self.assertIn("measured", advisor.memory_per_run(50000, 2, mem, True)[1])


class WorkdirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t231-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add_row(self, workdir, index, mesh, elements, peak, status="done",
                contact=True, code=None, meta=True, volume=BAMBOO_VOLUME):
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        store = study_db.RunStore(workdir / "study.db")
        values = {"x": float(index)}
        store.enqueue(values)
        row = store.get(study_db.canonical_hash(values))
        variant = workdir / "variants" / row["param_hash"][:16]
        (variant / "run").mkdir(parents=True, exist_ok=True)
        job = {"mesh": dict(mesh)}
        if contact:
            job["contacts"] = {"pairs": [{"a": "A", "b": "B"}]}
        (variant / "job.json").write_text(json.dumps(job))
        result = variant / "run" / "result.json"
        if status == "done":
            result.write_text(json.dumps({
                "status": "ok", "contact": contact,
                "mesh": {"elements": elements, "nodes": elements // 3,
                         "mesh_order": mesh["order"], "mesh_size": mesh["size"]},
                "results": {"mass_cad_volumes_mm3": {"Body": volume}}}))
        else:
            result.write_text(json.dumps({"status": "failed", "failure_code": code}))
            if meta:
                (variant / "run" / "mesh_meta.json").write_text(json.dumps({
                    "elements": elements, "nodes": elements * 2,
                    "mesh_order": mesh["order"], "mesh_size": mesh["size"],
                    "contact": contact, "volume_mm3": volume}))
        store.finish(row["run_id"], status, failure_code=code,
                     result_path=str(result), wall_time=120.0)
        if peak:
            self.assertTrue(runner.record_peak(store, row["run_id"], int(peak)))
        store.close()


class TestWorkdirCalibration(WorkdirCase):
    def test_rows_are_keyed_by_order_and_contact(self):
        self.add_row(self.tmp, 0, {"size": 8.0, "order": 1}, 5399, 187 * 1024 ** 2)
        self.add_row(self.tmp, 1, {"size": 8.0, "order": 2}, 5399, 682 * 1024 ** 2)
        calib = advisor.calibration(self.tmp, BAMBOO_STUDY)
        self.assertEqual(sorted(calib["memory"]), ["1+contact", "2+contact"])
        self.assertTrue(advisor.has_memory_basis(calib, 2, True))
        self.assertFalse(advisor.has_memory_basis(calib, 2, False))

    def test_legacy_result_without_the_flag_uses_the_job_contacts(self):
        self.add_row(self.tmp, 0, {"size": 8.0, "order": 1}, 5399, 187 * 1024 ** 2)
        for path in self.tmp.glob("variants/*/run/result.json"):
            payload = json.loads(path.read_text())
            payload.pop("contact")
            path.write_text(json.dumps(payload))
        calib = advisor.calibration(self.tmp, {})
        self.assertEqual(list(calib["memory"]), ["1+contact"])

    def test_watchdog_killed_run_gives_the_next_launch_a_basis(self):
        """The T-230 case replayed: the 3 mm order-2 run is killed (R001) at
        8.9 GB; its recorded peak now refuses the same launch."""
        mesh = {"size": 3.0, "order": 2}
        self.add_row(self.tmp, 0, mesh, 91646, T230_O2_CONTACT[0][1],
                     status="failed", code="R001")
        calib = advisor.calibration(self.tmp, BAMBOO_STUDY)
        self.assertIsNotNone(calib)
        self.assertTrue(calib["killed_only"])
        entry = calib["memory"]["2+contact"]
        self.assertEqual(entry["killed_rows"], 1)
        value, basis = advisor.memory_per_run(91646, 2, calib["memory"], True)
        self.assertAlmostEqual(value, 1.25 * T230_O2_CONTACT[0][1], delta=2)
        self.assertIn("killed by the watchdog", basis)
        with self.assertRaises(runner.RunnerMemoryError) as ctx:
            runner.memory_guard(BAMBOO_STUDY, 2, workdir=self.tmp, info=info(8.0))
        self.assertIn("try >=", str(ctx.exception))
        self.assertNotIn("default", str(ctx.exception))

    def test_other_failures_are_not_a_memory_measurement(self):
        """A run that died before the solver (e.g. the 207 MB IndexError of
        T-230) must not calibrate order 2 as cheap."""
        mesh = {"size": 3.0, "order": 2}
        self.add_row(self.tmp, 0, mesh, 91646, 207 * 1024 ** 2, status="failed",
                     code="UNKNOWN")
        self.add_row(self.tmp, 1, mesh, 91646, 300 * 1024 ** 2, status="failed",
                     code="R001", meta=False)
        self.assertIsNone(advisor.calibration(self.tmp, BAMBOO_STUDY))


class TestProbeGate(unittest.TestCase):
    def test_measured_basis_is_a_plain_limit(self):
        gate = runner.ProbeGate(3)
        self.assertFalse(gate.probing)
        self.assertTrue(all(gate.acquire() for _ in range(3)))
        self.assertEqual(gate.running, 3)

    def test_probe_runs_alone_then_workers_follow_the_measurement(self):
        answers = [(2, False, "probe measured: workers 2 of 4")]
        notes = []
        gate = runner.ProbeGate(4, probing=True, resolve=lambda: answers.pop(0),
                                note=notes.append)
        self.assertEqual(gate.limit, 1)
        self.assertTrue(gate.acquire())
        entered = []

        def second():
            entered.append(gate.acquire())

        thread = threading.Thread(target=second, daemon=True)
        thread.start()
        time.sleep(0.3)
        self.assertEqual(entered, [])          # blocked behind the probe
        gate.release(ran=True)
        thread.join(timeout=5)
        self.assertEqual(entered, [True])
        self.assertEqual(gate.limit, 2)        # never above what was measured
        self.assertFalse(gate.probing)
        self.assertIn("first sample runs alone", notes[0])

    def test_limit_never_exceeds_the_setting(self):
        gate = runner.ProbeGate(2, probing=True, resolve=lambda: (8, False, "ok"),
                                note=lambda text: None)
        gate.acquire()
        gate.release()
        self.assertEqual(gate.limit, 2)

    def test_probe_without_a_measurement_keeps_probing(self):
        gate = runner.ProbeGate(3, probing=True, resolve=lambda: (1, True, "again"),
                                note=lambda text: None)
        gate.acquire()
        gate.release()
        self.assertTrue(gate.probing)
        self.assertEqual(gate.limit, 1)

    def test_probe_that_does_not_fit_stops_launching(self):
        gate = runner.ProbeGate(3, probing=True, resolve=lambda: (0, False, "refused"),
                                note=lambda text: None)
        self.assertTrue(gate.acquire())
        gate.release()
        self.assertTrue(gate.stopped)
        self.assertFalse(gate.acquire())

    def test_a_sample_that_never_started_is_not_a_probe(self):
        gate = runner.ProbeGate(3, probing=True, resolve=lambda: (3, False, "ok"),
                                note=lambda text: None)
        gate.acquire()
        gate.release(ran=False)
        self.assertTrue(gate.probing)
        self.assertEqual(gate.probes, 0)


class TestStageGate(WorkdirCase):
    def test_probing_only_without_a_basis_for_this_combination(self):
        quiet = dict(note=lambda text: None)
        gate = runner.stage_gate(BAMBOO_STUDY, 2, (self.tmp,), **quiet)
        self.assertTrue(gate.probing)
        self.add_row(self.tmp, 0, {"size": 8.0, "order": 1}, 5399, 187 * 1024 ** 2)
        self.assertTrue(runner.stage_gate(BAMBOO_STUDY, 2, (self.tmp,), **quiet).probing)
        order1 = dict(BAMBOO_STUDY, mesh={"size": 8.0, "order": 1})
        self.assertFalse(runner.stage_gate(order1, 2, (self.tmp,), **quiet).probing)
        self.assertFalse(runner.stage_gate(BAMBOO_STUDY, 2, (self.tmp,),
                                           enabled=False).probing)

    def test_verify_runs_use_the_same_rule(self):
        """Only an order-2 basis exists: an order-1 mesh has none, so its first
        run is a probe too; the verify mesh (T-250: the study order) uses
        the order-2 basis."""
        study = dict(BAMBOO_STUDY, mesh={"size": 8.0, "order": 2})
        self.add_row(self.tmp, 0, {"size": 8.0, "order": 2}, 5399, 682 * 1024 ** 2)
        quiet = dict(note=lambda text: None)
        self.assertFalse(runner.stage_gate(study, 2, (self.tmp,), **quiet).probing)
        verify = runner.stage_gate(study, 2, (self.tmp,),
                                   mesh={"size": 5.333, "order": 1}, **quiet)
        self.assertTrue(verify.probing)
        plan = advisor.launch_plan(study, 2, include_verify=True,
                                   calib=advisor.calibration(self.tmp, study),
                                   info=info(64.0, 128.0))
        self.assertEqual(plan["memory_source"], "measured")
        # T-250 (G-128): the verify mesh is at the study order (2), so the
        # measured order-2 basis applies to it as well.
        self.assertEqual(plan["verify_order"], 2)
        self.assertEqual(plan["verify_memory_source"], "measured")
        self.assertFalse(plan["verify_probe"])
        self.assertNotIn("default (no measurement yet)", plan["verify_basis"])
        # A mesh that does not fit is still refused (the DOE mesh itself).
        tight = advisor.launch_plan(dict(study, mesh={"size": 3.0, "order": 2}), 1,
                                    include_verify=True,
                                    calib=advisor.calibration(self.tmp, study),
                                    info=info(3.0))
        self.assertTrue(tight["refuse"])

    def test_resolve_after_the_probe(self):
        study = dict(BAMBOO_STUDY, mesh={"size": 8.0, "order": 2})
        notes = []
        gate = runner.stage_gate(study, 2, (self.tmp,), note=notes.append,
                                 info_fn=lambda: info(8.0))
        self.assertTrue(gate.acquire())
        # The probe failed before the solver: nothing measured, probe again.
        self.add_row(self.tmp, 0, {"size": 8.0, "order": 2}, 5399, 207 * 1024 ** 2,
                     status="failed", code="UNKNOWN")
        gate.release()
        self.assertTrue(gate.probing)
        self.assertEqual(gate.limit, 1)
        self.assertTrue(gate.acquire())
        self.add_row(self.tmp, 1, {"size": 8.0, "order": 2}, 5399, 682 * 1024 ** 2)
        gate.release()
        self.assertFalse(gate.probing)
        self.assertEqual(gate.limit, 2)
        self.assertIn("probe measured", notes[-1])

    def test_killed_probe_stops_the_stage(self):
        notes = []
        gate = runner.stage_gate(BAMBOO_STUDY, 2, (self.tmp,), note=notes.append,
                                 info_fn=lambda: info(8.0))
        gate.acquire()
        self.add_row(self.tmp, 0, {"size": 3.0, "order": 2}, 91646,
                     T230_O2_CONTACT[0][1], status="failed", code="R001")
        gate.release()
        self.assertTrue(gate.stopped)
        self.assertFalse(gate.acquire())
        self.assertIn("no further sample starts", notes[-1])


STUB = r'''
import json, os, sys, time
from pathlib import Path
job_path = Path(sys.argv[1])
job = json.loads(job_path.read_text())
log = Path(os.environ["T231_LOG"])
with open(log, "a") as handle:
    handle.write("start %f\n" % time.time())
time.sleep(0.6)
run = job_path.parent / job.get("workdir", "run")
run.mkdir(parents=True, exist_ok=True)
(run / job.get("result", "result.json")).write_text(json.dumps({
    "status": "ok", "contact": True,
    "mesh": {"elements": 4000, "nodes": 8000, "mesh_order": 2, "mesh_size": 8.0},
    "results": {"mass_cad_volumes_mm3": {"Block": 240000.0}}}))
with open(log, "a") as handle:
    handle.write("end %f\n" % time.time())
'''


class TestRunBatchProbeFirst(unittest.TestCase):
    """run_batch with a python stub in place of the worker (nothing solves)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t231-batch-"))
        self.study_dir = self.tmp / "study_small"
        shutil.copytree(FIXTURE, self.study_dir)
        path = self.study_dir / "study.json"
        study = json.loads(path.read_text())
        study["mesh"] = {"size": 8.0, "order": 2}
        study["contacts"] = {"pairs": [{"a": "Block", "b": "Block", "type": "contact"}],
                             "overrides": []}
        for part in study["parts"]:
            part.pop("mesh", None)
            part["volume_mm3"] = 240000.0
        path.write_text(json.dumps(study))
        self.study_path = path
        self.stub = self.tmp / "stub.py"
        self.stub.write_text(STUB)
        self.log = self.tmp / "events.log"
        self.meminfo = self.tmp / "meminfo"
        self.meminfo.write_text("MemTotal: %d kB\nMemFree: 1 kB\nMemAvailable: %d kB\n"
                                % (15 * GIB // 1024, 8 * GIB // 1024))
        self._env = os.environ.get("T231_LOG")
        os.environ["T231_LOG"] = str(self.log)

    def tearDown(self):
        if self._env is None:
            os.environ.pop("T231_LOG", None)
        else:
            os.environ["T231_LOG"] = self._env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_batch(self, workdir, samples=4, workers=3):
        return runner.run_batch(
            self.study_path, samples=samples, workers=workers, seed=1,
            workdir=workdir, command=python_child(self.stub), stub=True,
            timeout=60, memory_check=True, meminfo_path=str(self.meminfo))

    def events(self):
        rows = [line.split() for line in self.log.read_text().splitlines()]
        return sorted((float(when), kind) for kind, when in rows)

    def test_first_sample_alone_then_the_measured_peak_raises_workers(self):
        summary = self.run_batch(self.tmp / "run")
        self.assertEqual(summary["completed"], 4)
        self.assertEqual(summary["workers"], 3)
        self.assertTrue(summary["memory"]["probe"])
        self.assertEqual(summary["memory"]["memory_source"], "default")
        probe = summary["memory_probe"]
        self.assertEqual(probe["probes"], 1)
        self.assertFalse(probe["probing"])
        self.assertEqual(probe["limit"], 3)
        self.assertIn("first sample runs alone", probe["events"][0])
        self.assertIn("probe measured", probe["events"][-1])
        events = self.events()
        kinds = [kind for _when, kind in events]
        # The probe starts and ends before any other sample starts.
        self.assertEqual(kinds[:2], ["start", "end"])
        # After it the remaining three overlap.
        running = peak = 0
        for _when, kind in events[2:]:
            running += 1 if kind == "start" else -1
            peak = max(peak, running)
        self.assertGreaterEqual(peak, 2)
        # The next launch in this workdir has a measured basis: no probe.
        again = self.run_batch(self.tmp / "run", samples=6)
        self.assertFalse(again["memory"]["probe"])
        self.assertEqual(again["memory"]["memory_source"], "measured")
        self.assertEqual(again["memory_probe"]["probes"], 0)

    def test_no_volume_runs_one_at_a_time_until_measured(self):
        study = json.loads(self.study_path.read_text())
        for part in study["parts"]:
            part.pop("volume_mm3")
        self.study_path.write_text(json.dumps(study))
        # No declared volume and the model cannot be read (inside the snap
        # FreeCAD could open it): 1 worker, said so.
        from unittest import mock
        # T-232: nor can the planned designs be evaluated.
        with mock.patch.object(runner, "model_volume", return_value=None), \
                mock.patch.object(runner, "evaluate_volumes", return_value=None):
            summary = self.run_batch(self.tmp / "run", samples=2, workers=2)
        self.assertEqual(summary["workers"], 1)
        self.assertIn("no geometry volume", summary["memory"]["message"])
        self.assertEqual(summary["completed"], 2)
        kinds = [kind for _when, kind in self.events()]
        self.assertEqual(kinds, ["start", "end", "start", "end"])

    def test_refusal_starts_nothing(self):
        study = json.loads(self.study_path.read_text())
        study["mesh"] = {"size": 1.0, "order": 2}
        self.study_path.write_text(json.dumps(study))
        with self.assertRaises(runner.RunnerMemoryError) as ctx:
            self.run_batch(self.tmp / "run", samples=2, workers=2)
        self.assertIn("try >=", str(ctx.exception))
        self.assertFalse(self.log.exists())


class TestLabels(unittest.TestCase):
    BBOX = {"diag_mm": 180.0, "min_extent_mm": 20.0, "volume_mm3": BAMBOO_VOLUME}

    def test_estimate_without_a_run_is_labelled_default(self):
        est = advisor.estimate(3.0, 2, None, samples=10, workers=2,
                               volume_mm3=BAMBOO_VOLUME, contact=True)
        self.assertTrue(est["available"])
        self.assertEqual(est["memory_label"], "default (no measurement yet)")
        self.assertIsNone(est["time_per_run_s"])
        lines = advisor.estimate_lines(est)
        self.assertIn("Memory estimate [default (no measurement yet)]", lines[1])
        self.assertIn("time n/a", lines[0])
        self.assertFalse(any(line.startswith("Campaign estimate") for line in lines))
        # Still nothing to estimate from without a volume.
        self.assertFalse(advisor.estimate(3.0, 2, None)["available"])

    def test_estimate_with_a_measured_basis_is_labelled_measured(self):
        calib = order1_calibration()
        one = advisor.estimate(3.0, 1, calib, contact=True)
        two = advisor.estimate(3.0, 2, calib, contact=True)
        self.assertEqual(one["memory_label"], "measured")
        self.assertEqual(two["memory_label"], "default (no measurement yet)")
        self.assertIn("Memory estimate [measured]", advisor.estimate_lines(one)[1])
        self.assertIn("Memory estimate [default (no measurement yet)]",
                      advisor.estimate_lines(two)[1])

    def test_advice_and_plan_use_the_same_numbers(self):
        for workers in (2, 4):
            payload = advisor.advice(BAMBOO_STUDY, bbox=self.BBOX, workers=workers,
                                     free_ram=8 * GIB, total_ram=15 * GIB)
            est, plan = payload["estimate"], payload["memory_plan"]
            self.assertEqual(est["memory_bytes"], plan["per_run_bytes"])
            self.assertEqual(est["elements"], plan["elements"])
            self.assertEqual(payload["memory_label"], "default (no measurement yet)")
            self.assertGreater(est["memory_bytes"], T230_O2_CONTACT[0][1])
            # Never 2 or 4 workers at 3 mm order 2 on this machine: refused,
            # with a coarser size that fits and a coarser recommendation.
            self.assertTrue(plan["refuse"])
            self.assertGreater(plan["fit_size_mm"], 3.0)
            self.assertGreater(payload["recommended"], 3.0)
            self.assertIn("memory", [row["key"] for row in payload["warnings"]])

    def test_cli_advice_lines_show_the_guard_decision(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("run_study_t231",
                                                      ROOT / "run_study.py")
        run_study = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(run_study)
        payload = advisor.advice(BAMBOO_STUDY, bbox=self.BBOX, workers=2,
                                 free_ram=8 * GIB, total_ram=15 * GIB)
        text = "\n".join(run_study._advice_lines(payload))
        self.assertIn("Launch guard (2 worker(s) requested): mesh 3 mm needs", text)
        self.assertIn("default (no measurement yet)", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
