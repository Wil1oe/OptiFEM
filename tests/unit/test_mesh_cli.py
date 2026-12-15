"""T-222 (F-02): one mesh default; CLI --mesh-size/--mesh-order stay in memory
and are recorded in run/optimization metadata; --mesh-advice --json shape."""

import argparse
import contextlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import mesh as mesh_mod  # noqa: E402
from OptiFEM.core import mesh_settings, runner, study as study_mod  # noqa: E402
from OptiFEM.gui import run_tab  # noqa: E402
from tests.envguard import fake_meminfo  # noqa: E402

_spec = importlib.util.spec_from_file_location("run_study_t222", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_study)

FIXTURE = ROOT / "tests" / "fixtures" / "study_small"
STUB = ROOT / "tools" / "stub_variant.py"


class Capture(Exception):
    pass


class TestSingleDefault(unittest.TestCase):
    def setUp(self):
        mesh_settings.clear_override()

    def tearDown(self):
        mesh_settings.clear_override()

    def test_runner_default(self):
        study = json.loads((FIXTURE / "study.json").read_text())
        base = FIXTURE / "model.FCStd"
        study.pop("mesh")
        job = runner.study_to_job(study, {}, base, FIXTURE)
        self.assertEqual(job["mesh"], mesh_settings.DEFAULT_MESH)
        self.assertEqual(mesh_settings.DEFAULT_MESH, {"size": 8.0, "order": 1})
        study["mesh"] = {"size": 3, "order": 2}
        job = runner.study_to_job(study, {}, base, FIXTURE)
        self.assertEqual(job["mesh"], {"size": 3.0, "order": 2})

    def test_mesh_function_defaults_equal_the_helper(self):
        seen = {}

        def capture(Part, gmsh, obj, out, name, size, requested_order):
            seen.update(size=size, order=requested_order)
            raise Capture()

        doc = types.SimpleNamespace(getObject=lambda name: types.SimpleNamespace(
            Name=name, Shape=object()))
        tmp = tempfile.mkdtemp(prefix="t222-mesh-")
        try:
            with mock.patch.dict(sys.modules, {"Part": types.ModuleType("Part")}), \
                    mock.patch.object(mesh_mod.shutil, "which", return_value="/bin/gmsh"), \
                    mock.patch.object(mesh_mod, "_mesh_single", side_effect=capture):
                with self.assertRaises(Capture):
                    mesh_mod.mesh(doc, ["Body"], {}, tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(seen, {"size": mesh_settings.DEFAULT_SIZE_MM,
                                "order": mesh_settings.DEFAULT_ORDER})

    def test_verify_mesh_derivation(self):
        base, fine, fallback = run_study._verify_meshes({})
        self.assertEqual(base, 8.0)
        self.assertEqual(fine, {"size": 5.333, "order": 1})
        self.assertEqual(fallback, {"size": 8.0, "order": 1})
        self.assertEqual(fine, mesh_settings.verify_mesh({}))
        walled = {"mesh": {"size": 8, "order": 1},
                  "parameters": [{"id": "Tube_OD", "min": 10.0, "max": 12.0},
                                 {"id": "Tube_Wall", "min": 2.0, "max": 4.0}]}
        self.assertEqual(run_study._verify_meshes(walled)[1], {"size": 3.0, "order": 1})
        tiny = {"mesh": {"size": 1.2, "order": 2}}
        # T-250 (G-128): the verify mesh runs at the study order.
        self.assertEqual(run_study._verify_meshes(tiny)[1], {"size": 1.0, "order": 2})
        self.assertEqual(run_study._verify_meshes(tiny)[2], {"size": 1.2, "order": 2})

    def test_preflight_uses_the_default(self):
        study = {"parameters": [{"id": "Tube_OD", "min": 10.0, "max": 12.0},
                                {"id": "Tube_Wall", "min": 2.0, "max": 4.0}]}
        rows = run_tab.preflight(study)
        mesh = [row for row in rows if row["key"] == "mesh-wall"][0]
        self.assertEqual(mesh["level"], "warn")
        self.assertIn("Mesh size 8 mm", mesh["text"])

    def test_min_wall_rules_are_shared(self):
        study = {"parameters": [{"id": "Tube_OD", "min": 10.0, "max": 12.0},
                                {"id": "Tube_Wall", "min": 2.0, "max": 4.0,
                                 "active": False}]}
        self.assertIsNone(run_study._min_wall_mm(study))
        self.assertEqual(run_tab._min_wall_mm(study), 6.0)


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t222-cli-"))
        shutil.copytree(FIXTURE, self.tmp / "study")
        self.study_path = self.tmp / "study" / "study.json"
        self.before = self.study_path.read_bytes()
        self.mtime = self.study_path.stat().st_mtime_ns
        mesh_settings.clear_override()

    def tearDown(self):
        mesh_settings.clear_override()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(run_study.runner, "cli_path", return_value="freecadcmd"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run_study.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def assertStudyUntouched(self):
        self.assertEqual(self.study_path.read_bytes(), self.before)
        self.assertEqual(self.study_path.stat().st_mtime_ns, self.mtime)


class TestCliOverride(CliCase):
    def batch(self, *extra):
        workdir = self.tmp / "run"
        code, out, err = self.main("--study", str(self.study_path), "--samples", "2",
                                   "--workers", "1", "--workdir", str(workdir),
                                   "--stub-script", str(STUB), "--json", *extra)
        self.assertEqual(code, 0, err[-2000:])
        summary = json.loads((workdir / "summary.json").read_text())
        jobs = [json.loads(path.read_text())
                for path in sorted(workdir.glob("variants/*/job.json"))]
        return summary, jobs, err

    def test_flags_are_not_written_and_are_recorded(self):
        summary, jobs, err = self.batch("--mesh-size", "3.5", "--mesh-order", "2")
        self.assertStudyUntouched()
        self.assertEqual(json.loads(self.before)["mesh"], {"size": 8, "order": 1})
        self.assertEqual(summary["mesh"], {"size": 3.5, "order": 2})
        self.assertEqual(summary["mesh_source"], "cli")
        self.assertEqual(summary["verify_mesh"], {"size": 2.333, "order": 2})
        self.assertEqual(len(jobs), 2)
        for job in jobs:
            self.assertEqual(job["mesh"], {"size": 3.5, "order": 2})
        self.assertIn("study.json unchanged", err)
        self.assertIsNotNone(mesh_settings.override())

    def test_only_order_keeps_the_study_size(self):
        summary, jobs, _err = self.batch("--mesh-order", "2")
        self.assertEqual(summary["mesh"], {"size": 8.0, "order": 2})
        self.assertStudyUntouched()

    def test_without_flags_the_study_mesh_is_recorded(self):
        summary, jobs, _err = self.batch()
        self.assertEqual(summary["mesh"], {"size": 8.0, "order": 1})
        self.assertEqual(summary["mesh_source"], "study")
        self.assertIsNone(mesh_settings.override())

    def test_bad_values_are_parser_errors(self):
        for extra in (["--mesh-order", "3"], ["--mesh-size", "-1"],
                      ["--mesh-size", "0"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
                run_study.main(["--study", str(self.study_path)] + extra)
            self.assertEqual(caught.exception.code, 2)

    def test_detach_forwards_the_flags(self):
        args = argparse.Namespace(study=str(self.study_path), samples=2, workers=1,
                                  seed=0, resume=False, keep_bulk=None,
                                  stub_script=None, mesh_size=3.5, mesh_order=2)
        command = run_study._detach_command(args, self.tmp / "run")
        self.assertIn("--mesh-size", command)
        self.assertEqual(command[command.index("--mesh-size") + 1], "3.5")
        self.assertEqual(command[command.index("--mesh-order") + 1], "2")


def fake_fea(calls):
    def run(study, study_path, values_list, workdir, workers, mesh_override=None):
        calls.append({"workdir": str(workdir), "mesh_override": mesh_override,
                      "effective": mesh_settings.effective_mesh(study)})
        records = []
        for values in values_list:
            a = float(values["A"])
            records.append({
                "ok": True, "values": dict(values), "peak_rss": 1,
                "param_hash": run_study.study_db.canonical_hash(values),
                "result": {"results": {"mass_kg": 0.01 * a, "mass_source": "cad",
                                       "max_stress_mpa": 40.0 / a,
                                       "max_displacement_mm": 1.0}}})
        return records
    return run


class TestOptimizeMetadata(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t222-opt-"))
        self.study_path = self.tmp / "study.json"
        data = study_mod.empty_study("t222", "model.FCStd")
        data["parameters"] = [
            {"id": "A", "label": "A", "type": "continuous", "unit": "mm",
             "min": 1.0, "max": 3.0, "value": 2.0,
             "binding": {"kind": "property", "object": "Body", "property": "Length"}}]
        data["parts"] = [{"name": "Body", "material": "Steel"}]
        data["optimization"] = {"limits": {"max_displacement_mm": 5.0,
                                           "max_stress_mpa": 30.0}}
        self.study_path.write_text(json.dumps(data, indent=2) + "\n")
        self.before = self.study_path.read_bytes()
        mesh_settings.clear_override()

    def tearDown(self):
        mesh_settings.clear_override()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def optimize(self, *extra):
        calls = []
        workdir = self.tmp / "wd"
        out = io.StringIO()
        with mock.patch.object(run_study, "_run_fea", side_effect=fake_fea(calls)), \
                mock.patch.object(run_study.runner, "cli_path", return_value="freecadcmd"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = run_study.main(["--study", str(self.study_path), "--optimize",
                                   "--optimize-samples", "6", "--optimize-workers", "1",
                                   "--selection", "direct", "--workdir", str(workdir)]
                                  + list(extra))
        artifact = json.loads((workdir / "optimization.json").read_text())
        return code, artifact, calls, out.getvalue()

    def test_override_recorded_in_optimization(self):
        code, artifact, calls, text = self.optimize("--mesh-size", "4", "--mesh-order", "2")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.study_path.read_bytes(), self.before)
        self.assertEqual(artifact["mesh"], {"size": 4.0, "order": 2})
        self.assertEqual(artifact["mesh_source"], "cli")
        self.assertEqual(artifact["verify_mesh"], {"size": 2.667, "order": 2})
        self.assertEqual(calls[0]["effective"], {"size": 4.0, "order": 2})
        self.assertEqual(calls[1]["mesh_override"], {"size": 2.667, "order": 2})
        self.assertIn("optimize: mesh 4 mm, order 2 (cli)", text)
        # The study (no mesh key) now differs from these results: stale.
        mesh_settings.clear_override()
        study = json.loads(self.study_path.read_text())
        self.assertTrue(mesh_settings.staleness(study, self.tmp / "wd")["stale"])

    def test_default_recorded_without_flags(self):
        code, artifact, calls, text = self.optimize()
        self.assertEqual(code, 0, text)
        self.assertEqual(artifact["mesh"], {"size": 8.0, "order": 1})
        self.assertEqual(artifact["mesh_source"], "default")
        study = json.loads(self.study_path.read_text())
        self.assertFalse(mesh_settings.staleness(study, self.tmp / "wd")["stale"])


class TestMeshAdvice(CliCase):
    BBOX = {"diag_mm": 162.0, "extents_mm": [60.0, 60.0, 140.0],
            "min_extent_mm": 50.0, "volume_mm3": 300000.0, "parts": ["Body"]}

    def test_json_shape_and_nothing_written(self):
        workdir = self.tmp / "run"
        # T-231: the model volume now gives a default-based estimate, and the
        # recommendation is capped by RAM, so the reading must be fixed.
        with fake_meminfo(available_gb=48, total_gb=64), \
                mock.patch.object(run_study, "_document_bbox",
                                  return_value=(dict(self.BBOX), "stub")):
            code, out, err = self.main("--study", str(self.study_path),
                                       "--workdir", str(workdir), "--mesh-advice",
                                       "--json", "--samples", "4", "--workers", "2")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        for key in ("effective", "recommended", "basis", "estimate",
                    "accuracy_band", "warnings", "verify_mesh"):
            self.assertIn(key, payload)
        self.assertEqual(payload["effective"], {"size": 8.0, "order": 1})
        self.assertEqual(payload["recommended"], 3.0)  # 162/50 = 3.24 -> 3.0
        self.assertEqual(payload["basis"]["diag_mm"], 162.0)
        self.assertEqual(payload["basis"]["divisor"], 50.0)
        # No run yet: elements from the default k and the model volume,
        # memory from the default, no time.
        self.assertTrue(payload["estimate"]["available"])
        self.assertEqual(payload["estimate"]["memory_label"],
                         "default (no measurement yet)")
        self.assertIsNone(payload["estimate"]["time_per_run_s"])
        self.assertIn("run a pilot", payload["estimate"]["basis"])
        self.assertEqual(payload["memory_plan"]["memory_source"], "default")
        self.assertEqual(payload["accuracy_band"]["label"], "heuristic")
        self.assertEqual(payload["verify_mesh"], {"size": 5.333, "order": 1})
        self.assertIsInstance(payload["warnings"], list)
        self.assertFalse(workdir.exists())
        self.assertStudyUntouched()

    def test_advice_follows_the_override(self):
        with fake_meminfo(available_gb=480, total_gb=512), \
                mock.patch.object(run_study, "_document_bbox",
                                  return_value=(dict(self.BBOX), "stub")):
            code, out, _err = self.main("--study", str(self.study_path), "--mesh-advice",
                                        "--json", "--mesh-order", "2")
        payload = json.loads(out)
        self.assertEqual(payload["effective"], {"size": 8.0, "order": 2})
        self.assertEqual(payload["recommended"], 4.0)  # 162/40 = 4.05 -> 4.0
        self.assertEqual(payload["basis"]["divisor"], 40.0)
        self.assertStudyUntouched()


if __name__ == "__main__":
    unittest.main(verbosity=2)
