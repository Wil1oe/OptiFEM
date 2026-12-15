"""T-232 (G-113): the memory guard sizes one run from the LARGEST design the
stage can run (planned samples, else the parameter-range corners), not the
base model volume.

Fakes only: a python volume function in place of the CAD recompute, explicit
meminfo dicts / a fake meminfo file and a python stub in place of the worker.
No FreeCAD, no worker and no ccx start here.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import mesh_advisor as advisor  # noqa: E402
from OptiFEM.core import runner  # noqa: E402
from OptiFEM.core import study_db  # noqa: E402
from runner.childcmd import python_child  # noqa: E402

GIB = 1024 ** 3
FIXTURE = ROOT / "tests" / "fixtures" / "study_small"

# Evidence T-231 (smoke/o2-8mm, fixed-connector bamboo joint) and T-230
# (smoke/o2-3mm-harness-fixed): CAD volumes from result.json
# mass_cad_volumes_mm3, the base model's from the T-231 --mesh-advice bbox.
BASE_VOLUME = 196349.540849                      # OD 50 / wall 10 (base model)
V_80 = 244527.974244 + 261993.228193             # OD 80.3 / wall 11.3 = 506,521
V_63 = 130544.159582 + 181684.914842             # OD 63.1 / wall 7.5 = 312,229
OD_80 = {"Bamboo_OD": 80.30708718349977, "Bamboo_Wall_Thickness": 11.275345128697108}
OD_63 = {"Bamboo_OD": 63.05096387628413, "Bamboo_Wall_Thickness": 7.477175435459705}
T230_MEASURED_PEAK = 8883146752                   # 8.27 GiB, killed, lower bound
# T-231 o2-8mm (order 2 + contact, 8 mm): elements and peak RSS per variant.
T231_O2_8MM = ((5399, 684556288, V_80), (3941, 519921664, V_63))


def bamboo_study(size=3.0, order=2):
    return {
        "mesh": {"size": size, "order": order},
        "contacts": {"pairs": [{"a": "Body", "b": "Body001", "type": "contact"}]},
        "parts": [{"name": "Body"}, {"name": "Body001"}],
        "parameters": [
            {"id": "Length", "fixed": True, "value": None, "min": None, "max": None,
             "binding": {"kind": "property", "object": "Pad", "property": "Length"}},
            {"id": "Bamboo_OD", "type": "continuous", "min": 45.0, "max": 90.0,
             "value": 50.0, "binding": {"kind": "constraint", "sketch": "Sketch",
                                        "constraint_index": 1}},
            {"id": "Bamboo_Wall_Thickness", "type": "continuous", "min": 5.0,
             "max": 15.0, "value": 10.0,
             "binding": {"kind": "constraint", "sketch": "Sketch",
                         "constraint_index": 3}}],
    }


def bamboo_volume(values):
    """Fake CAD: the measured volumes at the measured designs, else a tube
    plus plug that grows with OD and wall (monotone, like the real model)."""
    if values is None:
        return BASE_VOLUME
    od = float(values["Bamboo_OD"])
    wall = float(values["Bamboo_Wall_Thickness"])
    for known, volume in ((OD_80, V_80), (OD_63, V_63)):
        if abs(od - known["Bamboo_OD"]) < 1e-6 \
                and abs(wall - known["Bamboo_Wall_Thickness"]) < 1e-6:
            return volume
    return 100.0 * 4.0 * wall * (od - wall) + 40.0 * od * od


class FakeCad:
    def __init__(self, fn=bamboo_volume, available=True):
        self.fn = fn
        self.available = available
        self.calls = []

    def __call__(self, value_sets):
        self.calls.append(list(value_sets))
        if not self.available:
            return None
        return [self.fn(values) for values in value_sets]


def info(available_gb, total_gb=15.0):
    return {"total": int(total_gb * GIB), "available": int(available_gb * GIB)}


class TestPlannedVolumes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t232-vol-"))
        self.model = self.tmp / "model.FCStd"
        self.model.write_bytes(b"fake model")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_planned_sample_volumes_drive_the_max(self):
        planned = [dict(OD_63, Length=None), dict(OD_80, Length=None)]
        basis = runner.design_volumes(bamboo_study(), self.model, planned,
                                      cache_dir=self.tmp, evaluator=FakeCad())
        self.assertAlmostEqual(basis["volume_mm3"], V_80)
        self.assertEqual(basis["source"], "planned samples")
        self.assertAlmostEqual(basis["base_volume_mm3"], BASE_VOLUME)
        self.assertAlmostEqual(basis["ratio"], V_80 / BASE_VOLUME)
        self.assertEqual(basis["largest"]["hash"],
                         study_db.canonical_hash(planned[1]))
        self.assertIn("largest planned design Bamboo_OD=80.31, "
                      "Bamboo_Wall_Thickness=11.28: V = 2.58 x base", basis["text"])
        self.assertEqual(len(basis["per_sample"]), 2)

    def test_volumes_are_cached_per_parameter_hash(self):
        planned = [dict(OD_80, Length=None)]
        cad = FakeCad()
        runner.design_volumes(bamboo_study(), self.model, planned,
                              cache_dir=self.tmp, evaluator=cad)
        cache = json.loads((self.tmp / runner.VOLUME_CACHE).read_text())
        self.assertIn(study_db.canonical_hash(planned[0]), cache["volumes"])
        self.assertIn("base", cache["volumes"])
        again = FakeCad()
        basis = runner.design_volumes(bamboo_study(), self.model, planned,
                                      cache_dir=self.tmp, evaluator=again)
        self.assertEqual(again.calls, [])
        self.assertAlmostEqual(basis["volume_mm3"], V_80)
        # A changed model invalidates the cache.
        self.model.write_bytes(b"another model")
        third = FakeCad()
        runner.design_volumes(bamboo_study(), self.model, planned,
                              cache_dir=self.tmp, evaluator=third)
        self.assertEqual(len(third.calls), 1)
        self.assertIsNone(third.calls[0][0])   # the base model first

    def test_parameter_bound_corners(self):
        cad = FakeCad()
        basis = runner.design_volumes(bamboo_study(), self.model, [], bounds=True,
                                      evaluator=cad)
        self.assertEqual(basis["source"], "parameter bounds")
        self.assertEqual(basis["largest"]["values"]["Bamboo_OD"], 90.0)
        self.assertEqual(basis["largest"]["values"]["Bamboo_Wall_Thickness"], 15.0)
        self.assertIn("all 4 corners", basis["text"])
        evaluated = [values for call in cad.calls for values in call if values]
        self.assertEqual(len(evaluated), 4)
        self.assertGreater(basis["volume_mm3"], V_80)

    def test_monotone_approximation_beyond_the_corner_limit(self):
        study = {"parameters": [{"id": "p%d" % i, "type": "continuous", "min": 1.0,
                                 "max": 2.0, "value": 1.5} for i in range(6)],
                 "parts": [{"name": "Body"}]}
        # Volume grows with p0..p4 and shrinks with p5.
        cad = FakeCad(lambda v: 1000.0 if v is None else
                      1000.0 * (sum(v["p%d" % i] for i in range(5)) - v["p5"]))
        found = advisor.bound_volumes(study, cad)
        self.assertIn("monotone approximation", found["method"])
        self.assertEqual(len(found["points"]), 2 * 6 + 1)
        corner = found["points"][-1]["values"]
        self.assertEqual([corner["p%d" % i] for i in range(6)],
                         [2.0, 2.0, 2.0, 2.0, 2.0, 1.0])
        basis = advisor.volume_basis(1000.0, found["points"], source="parameter bounds",
                                     method=found["method"])
        self.assertAlmostEqual(basis["volume_mm3"], 9000.0)

    def test_cad_unavailable_falls_back_to_base_times_the_safety_factor(self):
        self.assertGreaterEqual(advisor.VOLUME_FALLBACK_FACTOR, 2.0)
        basis = runner.design_volumes(bamboo_study(), self.model,
                                      [dict(OD_80, Length=None)], cache_dir=self.tmp,
                                      evaluator=FakeCad(available=False),
                                      base_volume=BASE_VOLUME)
        self.assertEqual(basis["source"], "fallback")
        self.assertAlmostEqual(basis["volume_mm3"], 2.0 * BASE_VOLUME)
        self.assertIn("not evaluated", basis["text"])
        self.assertIn("2 x base", basis["text"])
        self.assertFalse(basis["cad_available"])
        self.assertFalse((self.tmp / runner.VOLUME_CACHE).exists())
        # Nothing at all: no volume (the guard then admits 1 worker).
        self.assertIsNone(runner.design_volumes(
            bamboo_study(), self.model, [dict(OD_80, Length=None)],
            evaluator=FakeCad(available=False)))

    def test_a_design_that_does_not_recompute_counts_as_the_fallback(self):
        cad = FakeCad(lambda v: None if v and v["Bamboo_OD"] > 80 else bamboo_volume(v))
        basis = runner.design_volumes(bamboo_study(), self.model,
                                      [dict(OD_63, Length=None),
                                       dict(OD_80, Length=None)], evaluator=cad)
        self.assertAlmostEqual(basis["volume_mm3"], 2.0 * BASE_VOLUME)
        self.assertIn("1 of 2 designs could not be evaluated", basis["text"])

    def test_largest_of_planned_and_bounds(self):
        planned = runner.design_volumes(bamboo_study(), self.model,
                                        [dict(OD_63, Length=None)], bounds=True,
                                        evaluator=FakeCad())
        self.assertEqual(planned["source"], "parameter bounds")
        self.assertIn("max of", planned["text"])


class TestMeasuredFixture(unittest.TestCase):
    """The T-230/T-231 numbers: OD 80.3/11.3 at 3 mm order 2."""

    def basis(self):
        return advisor.volume_basis(
            BASE_VOLUME, [{"values": OD_80, "volume_mm3": V_80, "hash": "a"},
                          {"values": OD_63, "volume_mm3": V_63, "hash": "b"}])

    def test_base_volume_alone_under_predicts(self):
        # What T-231 projected before any run: the bug this task fixes.
        plan = advisor.memory_plan(3.0, 2, 2, volume_mm3=BASE_VOLUME, info=info(8.0),
                                   contact=True)
        self.assertLess(plan["per_run_bytes"], T230_MEASURED_PEAK)

    def test_defaults_with_the_largest_design_cover_the_measured_peak(self):
        plan = advisor.memory_plan(3.0, 2, 2, info=info(8.0), contact=True,
                                   volume_info=self.basis())
        self.assertGreaterEqual(plan["per_run_bytes"], T230_MEASURED_PEAK)
        self.assertTrue(plan["refuse"])
        self.assertEqual(plan["workers"], 0)
        self.assertIn("largest planned design, V = 2.58 x base", plan["message"])
        self.assertIn("Bamboo_OD=80.31", plan["basis"])
        self.assertIn("V=506521", plan["elements_basis"])

    def test_calibration_with_the_largest_design_covers_the_measured_peak(self):
        rows = [{"elements": n, "size": 8.0, "order": 2, "volume_mm3": v,
                 "wall_time_s": 100.0, "peak_rss_bytes": peak, "contact": True}
                for n, peak, v in T231_O2_8MM]
        calib = advisor.calibration_from_rows(rows)
        self.assertTrue(advisor.has_memory_basis(calib, 2, True))
        plan = advisor.memory_plan(3.0, 2, 2, calib=calib, info=info(8.0),
                                   contact=True, volume_info=self.basis())
        self.assertGreaterEqual(plan["per_run_bytes"], T230_MEASURED_PEAK)
        self.assertTrue(plan["refuse"])
        # Elements follow the sample volume: k from the 8 mm runs x V_80.
        self.assertEqual(plan["elements"], int(round(calib["k"] * V_80 / 27.0)))

    def test_runner_guard_refuses_two_workers_on_a_15_gb_machine(self):
        with self.assertRaises(runner.RunnerMemoryError) as ctx:
            runner.memory_guard(bamboo_study(), 2, info=info(8.0),
                                volumes=self.basis())
        self.assertIn("largest planned design", str(ctx.exception))

    def test_verify_estimate_uses_the_largest_design(self):
        plan = advisor.memory_plan(8.0, 1, 2, info=info(8.0), contact=True,
                                   include_verify=True, verify_size=5.333,
                                   volume_info=self.basis())
        expected = advisor.estimate_elements(5.333, None, V_80)[0]
        self.assertEqual(plan["verify_elements"], int(round(expected)))


STUB = r'''
import json, os, sys, time
from pathlib import Path
job_path = Path(sys.argv[1])
job = json.loads(job_path.read_text())
with open(os.environ["T232_LOG"], "a") as handle:
    handle.write("start %s %f\n" % (job_path.parent.name, time.time()))
time.sleep(0.3)
run = job_path.parent / job.get("workdir", "run")
run.mkdir(parents=True, exist_ok=True)
(run / job.get("result", "result.json")).write_text(json.dumps({
    "status": "ok", "contact": False,
    "mesh": {"elements": 400, "nodes": 800, "mesh_order": 1, "mesh_size": 8.0},
    "results": {"mass_cad_volumes_mm3": {"Block": 8000.0}}}))
'''


def block_volume(values):
    if values is None:
        return 8000.0
    return float(values["Length"]) * float(values["Width"]) * 20.0


class TestProbeIsTheLargest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t232-probe-"))
        self.study_dir = self.tmp / "study_small"
        shutil.copytree(FIXTURE, self.study_dir)
        path = self.study_dir / "study.json"
        study = json.loads(path.read_text())
        study["mesh"] = {"size": 8.0, "order": 1}
        for part in study["parts"]:
            part.pop("mesh", None)
        path.write_text(json.dumps(study))
        self.study_path = path
        self.stub = self.tmp / "stub.py"
        self.stub.write_text(STUB)
        self.log = self.tmp / "events.log"
        self.meminfo = self.tmp / "meminfo"
        self.meminfo.write_text("MemTotal: %d kB\nMemFree: 1 kB\nMemAvailable: %d kB\n"
                                % (15 * GIB // 1024, 8 * GIB // 1024))
        self._env = os.environ.get("T232_LOG")
        os.environ["T232_LOG"] = str(self.log)

    def tearDown(self):
        if self._env is None:
            os.environ.pop("T232_LOG", None)
        else:
            os.environ["T232_LOG"] = self._env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_run_batch_probe_is_the_largest_planned_sample(self):
        cad = FakeCad(block_volume)
        with mock.patch.object(runner, "evaluate_volumes",
                               side_effect=lambda study, doc, sets: cad(sets)):
            summary = runner.run_batch(
                self.study_path, samples=5, workers=3, seed=3,
                workdir=self.tmp / "run", command=python_child(self.stub), stub=True,
                timeout=60, memory_check=True, meminfo_path=str(self.meminfo))
        self.assertEqual(summary["completed"], 5)
        volume = summary["memory_volume"]
        # The largest of the planned samples by the fake CAD.
        store = study_db.RunStore(self.tmp / "run" / "study.db")
        planned = [json.loads(row["parameters"]) for row in store.rows()]
        store.close()
        biggest = max(planned, key=block_volume)
        self.assertEqual(volume["largest"]["hash"], study_db.canonical_hash(biggest))
        self.assertEqual(volume["source"], "planned samples")
        starts = [line.split() for line in self.log.read_text().splitlines()]
        first = starts[0][1]
        self.assertEqual(first, volume["largest"]["hash"][:16])
        self.assertEqual(summary["memory_probe"]["probe_sample"],
                         volume["largest"]["hash"])
        self.assertTrue(any("the probe is the largest planned sample" in text
                            for text in summary["memory_probe"]["events"]))
        self.assertIn("largest planned design", summary["memory"]["message"])

    def test_probe_gate_waits_for_the_first_key(self):
        gate = runner.ProbeGate(2, probing=True, first="big",
                                resolve=lambda: (2, False, "ok"), note=lambda t: None)
        import threading
        order = []

        def take(key):
            gate.acquire(key)
            order.append(key)
            gate.release(True, key)

        small = threading.Thread(target=take, args=("small",))
        small.start()
        small.join(0.3)
        self.assertEqual(order, [])          # waits for the largest design
        take("big")
        small.join(5)
        self.assertEqual(order, ["big", "small"])


class TestOptimizePhases(unittest.TestCase):
    def setUp(self):
        from OptiFEM.cli import run_study  # noqa: F401
        self.tmp = Path(tempfile.mkdtemp(prefix="t232-opt-"))
        self.model = self.tmp / "model.FCStd"
        self.model.write_bytes(b"fake")
        self.study_path = self.tmp / "study.json"
        study = bamboo_study(size=8.0, order=1)
        study["base_document"] = "model.FCStd"
        study["material"] = {"name": "Steel", "density": 7850.0,
                             "youngs_modulus": 210000.0, "poissons_ratio": 0.3}
        self.study_path.write_text(json.dumps(study))
        self.study = study

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_study_module(self):
        from OptiFEM.cli import run_study
        return run_study

    def test_verify_uses_its_own_sample_volume_and_verify_mesh(self):
        run_study = self.run_study_module()
        verify_point = dict(OD_63, Length=None)
        workers, volumes = run_study._phase_memory(
            self.study, self.study_path, [verify_point], self.tmp / "verify", 2,
            {"size": 5.333, "order": 1}, (self.tmp,), cache_dir=self.tmp,
            info=info(8.0), evaluator=FakeCad())
        self.assertAlmostEqual(volumes["volume_mm3"], V_63)
        self.assertEqual(workers, 2)
        # The same verify point at 3 mm order 2 does not fit: nothing starts.
        with self.assertRaises(SystemExit) as ctx:
            run_study._phase_memory(
                self.study, self.study_path, [dict(OD_80, Length=None)],
                self.tmp / "verify", 2, {"size": 3.0, "order": 2}, (self.tmp,),
                cache_dir=self.tmp, info=info(8.0), evaluator=FakeCad())
        self.assertIn("largest planned design", str(ctx.exception))

    def test_optimize_launch_covers_doe_and_the_ranges(self):
        run_study = self.run_study_module()
        basis = run_study._optimize_volumes(self.study, self.study_path, self.tmp,
                                            samples=6, seed=0, evaluator=FakeCad())
        self.assertEqual(basis["largest"]["values"]["Bamboo_OD"], 90.0)
        self.assertIn("max of", basis["text"])

    def test_run_fea_probe_is_the_largest_sample(self):
        run_study = self.run_study_module()
        import importlib
        core_runner = importlib.import_module("OptiFEM.core.runner")
        live_advisor = importlib.import_module("OptiFEM.core.mesh_advisor")
        launched = []

        def fake_run_one(command, job_path, variant_dir, timeout, **_kwargs):
            launched.append(Path(variant_dir).name)
            out = Path(variant_dir) / "run" / "result.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"status": "ok"}))
            return {"returncode": 0, "timed_out": False, "wall_time": 0.01,
                    "peak_rss": 0, "log": "", "oom": False}

        values = [{"Length": None, "Bamboo_OD": od, "Bamboo_Wall_Thickness": 8.0}
                  for od in (50.0, 60.0, 85.0, 70.0)]
        saved = dict(run_study._MEMORY)
        run_study._MEMORY.update({"resume": False, "timeout_s": 60,
                                  "root": str(self.tmp), "allow_overcommit": False})
        cad = FakeCad()
        try:
            with mock.patch.object(core_runner, "_run_one", side_effect=fake_run_one), \
                    mock.patch.object(core_runner, "cli_command", return_value=["x"]), \
                    mock.patch.object(core_runner, "cli_path", return_value="x"), \
                    mock.patch.object(core_runner, "evaluate_volumes",
                                      side_effect=lambda s, d, sets: cad(sets)), \
                    mock.patch.object(live_advisor, "meminfo", return_value=info(8.0)):
                run_study._run_fea(self.study, self.study_path, values,
                                   self.tmp / "doe", 2)
        finally:
            run_study._MEMORY.clear()
            run_study._MEMORY.update(saved)
        self.assertEqual(launched[0], study_db.canonical_hash(values[2])[:16])
        self.assertEqual(len(launched), 4)


class TestLabels(unittest.TestCase):
    def basis(self):
        return advisor.volume_basis(BASE_VOLUME, [
            {"values": {"Bamboo_OD": 90.0, "Bamboo_Wall_Thickness": 15.0},
             "volume_mm3": 2 * BASE_VOLUME, "hash": "c"}],
            source="parameter bounds", method="all 4 corners of the parameter ranges")

    def test_advice_shows_base_and_largest_and_plans_with_the_largest(self):
        study = bamboo_study(size=8.0, order=1)
        bbox = {"diag_mm": 122.5, "min_extent_mm": 30.0, "volume_mm3": BASE_VOLUME}
        payload = advisor.advice(study, bbox=bbox, workers=2, free_ram=8 * GIB,
                                 total_ram=15 * GIB, volume_info=self.basis())
        span = payload["estimate"]["design_range"]
        self.assertLess(span["base_memory_bytes"], span["largest_memory_bytes"])
        self.assertEqual(payload["estimate_base"]["memory_bytes"],
                         span["base_memory_bytes"])
        self.assertEqual(payload["memory_plan"]["per_run_bytes"],
                         span["largest_memory_bytes"])
        lines = advisor.estimate_lines(payload["estimate"])
        text = "\n".join(lines)
        self.assertIn("(base, ~", text)
        self.assertIn("(largest design, ~", text)
        self.assertIn("largest design in the parameter ranges", text)
        self.assertTrue(lines[0].startswith("Estimate (largest design)"))

    def test_without_a_volume_basis_the_lines_are_unchanged(self):
        est = advisor.estimate(3.0, 2, None, volume_mm3=BASE_VOLUME, contact=True)
        lines = advisor.estimate_lines(est)
        self.assertTrue(lines[0].startswith("Estimate: "))
        self.assertFalse(any(line.startswith("Per run [") for line in lines))

    def test_cli_advice_lines(self):
        from OptiFEM.cli import run_study
        tmp = Path(tempfile.mkdtemp(prefix="t232-cli-"))
        try:
            study = bamboo_study(size=3.0, order=2)
            study["schema"] = "optifem/study/v1"
            study["name"] = "bamboo"
            study["base_document"] = "model.FCStd"
            (tmp / "model.FCStd").write_bytes(b"fake")
            path = tmp / "study.json"
            path.write_text(json.dumps(study))
            bbox = {"diag_mm": 122.5, "min_extent_mm": 30.0, "volume_mm3": BASE_VOLUME}
            with mock.patch.object(advisor, "meminfo", return_value=info(8.0)), \
                    mock.patch.object(run_study, "_study_load", return_value=study):
                payload = run_study.mesh_advice(
                    path, tmp / "run", workers=2, bbox=bbox,
                    volume_info=advisor.volume_basis(BASE_VOLUME, [
                        {"values": OD_80, "volume_mm3": V_80, "hash": "a"}]))
            self.assertGreaterEqual(payload["estimate"]["memory_bytes"],
                                    T230_MEASURED_PEAK)
            self.assertEqual(payload["memory_plan"]["workers"], 0)
            text = "\n".join(run_study._advice_lines(payload))
            self.assertIn("Per run [default (no measurement yet)]", text)
            self.assertIn("largest planned design", text)
            self.assertFalse((tmp / "run").exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_cli_range_volumes_never_write(self):
        from OptiFEM.cli import run_study
        tmp = Path(tempfile.mkdtemp(prefix="t232-cli-"))
        try:
            study = bamboo_study()
            study["base_document"] = "model.FCStd"
            (tmp / "model.FCStd").write_bytes(b"fake")
            path = tmp / "study.json"
            path.write_text(json.dumps(study))
            (tmp / "run").mkdir()
            basis = run_study._range_volumes(study, path, tmp / "run",
                                             evaluator=FakeCad())
            self.assertEqual(basis["source"], "parameter bounds")
            self.assertEqual(list((tmp / "run").iterdir()), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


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


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestMeshPanelRange(unittest.TestCase):
    """Run tab Mesh group (offscreen): base vs largest design, and the
    launch gate uses the largest."""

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
        from OptiFEM.core import mesh_settings
        mesh_settings.clear_override()
        self.tmp = Path(tempfile.mkdtemp(prefix="t232-panel-"))
        payload = make_study()
        payload["mesh"] = {"size": 8.0, "order": 1}
        self.path = write_study(self.tmp, payload)
        from OptiFEM.gui import run_widget
        bbox = {"diag_mm": 150.0, "extents_mm": [60.0, 60.0, 128.0],
                "min_extent_mm": 20.0, "volume_mm3": 300000.0, "parts": ["Pad"]}
        self.widget = run_widget.Run.create(
            None, self.path, self.tmp / "run",
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kwargs: (4242, ["stub"]),
            mesh_confirm=lambda plan, advice: (True, False),
            mesh_bbox=lambda study, path: dict(bbox),
            panel_refresh=lambda *args, **kwargs: [])
        self.widget.memory_info = info(8.0)
        self.calls = []

        def volumes(study, path):
            self.calls.append(path)
            return advisor.volume_basis(300000.0, [
                {"values": {"Length": 24.0, "Width": 24.0}, "volume_mm3": 600000.0,
                 "hash": "big"}], source="parameter bounds",
                method="all 4 corners of the parameter ranges")

        self.widget.mesh_volumes = volumes
        self.widget.load_mesh(force=True)

    def tearDown(self):
        self.widget.timer.stop()
        self.widget.watch_timer.stop()
        self.widget.widget.deleteLater()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_panel_shows_base_and_largest(self):
        text = self.widget.mesh_estimate_label.toolTip()
        self.assertIn("Estimate (largest design)", text)
        self.assertIn("(base, ~", text)
        self.assertIn("(largest design, ~", text)
        span = self.widget.mesh_advice["estimate"]["design_range"]
        self.assertEqual(span["largest_volume_mm3"], 600000.0)

    def test_launch_gate_uses_the_largest(self):
        plan = self.widget.memory_plan("campaign", 2)
        self.assertEqual(plan["volume_mm3"], 600000.0)
        self.assertIn("largest design in the parameter ranges", plan["basis"])
        # Evaluated once per parameter set, not on every refresh.
        self.widget.update_mesh_panel()
        self.widget.memory_plan("campaign", 2)
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
