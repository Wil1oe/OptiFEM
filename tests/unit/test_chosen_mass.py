"""T-145: chosen mass comes from the verify record; ranges and CLI are recorded."""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import vtk_export

_spec = importlib.util.spec_from_file_location("run_study_t145", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_study)

_wspec = importlib.util.spec_from_file_location(
    "optifem_worker_t145", ROOT / "Mod" / "OptiFEM" / "worker.py")
worker = importlib.util.module_from_spec(_wspec)
_wspec.loader.exec_module(worker)


def record(mass=None, source=None, stress=10.0, disp=0.1, ok=True):
    results = {"max_stress_mpa": stress, "max_displacement_mm": disp}
    if mass is not None:
        results["mass_kg"] = mass
    if source is not None:
        results["mass_source"] = source
    return {"ok": ok, "values": {"Tube_OD": 14.5}, "result": {"results": results},
            "peak_rss": 1, "mesh": {"elements": 10}}


class TestChosenMass(unittest.TestCase):
    def setUp(self):
        run_study.DISP_LIMIT_MM = 5.0
        run_study.STRESS_LIMIT_MPA = 30.0
        # Declared volumes make the heuristic disagree with the record.
        self.study = {"material": {"density": 2700.0},
                      "parts": [{"name": "Tube", "volume_mm3": 50000.0}]}

    def test_record_mass_and_source_are_copied(self):
        verified = run_study._verified_from_records(
            [record(mass=0.0643, source="mesh")], self.study)
        self.assertEqual(len(verified), 1)
        self.assertAlmostEqual(verified[0]["mass_kg"], 0.0643, places=12)
        self.assertEqual(verified[0]["mass_source"], "mesh")
        heuristic = run_study._mass_from_values({"Tube_OD": 14.5}, self.study)
        self.assertNotAlmostEqual(heuristic, 0.0643, places=6)
        self.assertAlmostEqual(verified[0]["mass_kg"], 0.0643, places=12)

    def test_declared_source_is_preserved(self):
        verified = run_study._verified_from_records(
            [record(mass=0.015239007, source="declared")], self.study)
        self.assertEqual(verified[0]["mass_source"], "declared")
        self.assertAlmostEqual(verified[0]["mass_kg"], 0.015239007, places=12)

    def test_missing_mass_falls_back_to_the_heuristic(self):
        verified = run_study._verified_from_records([record()], self.study)
        self.assertAlmostEqual(verified[0]["mass_kg"],
                               run_study._mass_from_values({"Tube_OD": 14.5}, self.study),
                               places=12)
        self.assertEqual(verified[0]["mass_source"], "declared")

    def test_failed_records_are_skipped(self):
        self.assertEqual(run_study._verified_from_records(
            [record(mass=0.06, ok=False)], self.study), [])


class TestVtuRanges(unittest.TestCase):
    def test_null_ranges_are_rejected(self):
        entries = [{"label": "baseline", "scalar_range": None},
                   {"label": "optimum", "scalar_range": None}]
        problems = vtk_export.require_ranges(entries)
        self.assertTrue(problems)
        self.assertTrue(any("baseline" in p for p in problems))
        self.assertTrue(any("optimum" in p for p in problems))

    def test_zero_ranges_are_rejected(self):
        entries = [{"label": "baseline",
                    "scalar_range": {"displacement_magnitude": [0.0, 0.0],
                                     "von_mises_stress": [0.0, 0.0]}},
                   {"label": "optimum",
                    "scalar_range": {"displacement_magnitude": [0.0, 0.002],
                                     "von_mises_stress": [0.0, 1.5]}}]
        problems = vtk_export.require_ranges(entries)
        self.assertTrue(any("baseline" in p for p in problems))

    def test_real_ranges_pass(self):
        entries = [{"label": "baseline",
                    "scalar_range": {"displacement_magnitude": [0.0, 0.0378],
                                     "von_mises_stress": [0.0, 19.5]}},
                   {"label": "optimum",
                    "scalar_range": {"displacement_magnitude": [0.0, 0.0247],
                                     "von_mises_stress": [0.0, 16.9]}}]
        self.assertEqual(vtk_export.require_ranges(entries), [])


class TestWorkerCli(unittest.TestCase):
    def test_job_cli_wins_over_lookup(self):
        versions = worker.collect_versions({"freecad_cli": "/snap/bin/freecad.cmd"})
        self.assertEqual(versions["freecad_cli"], "/snap/bin/freecad.cmd")
        self.assertNotIn("freecad_cli_error", versions)


if __name__ == "__main__":
    unittest.main()
