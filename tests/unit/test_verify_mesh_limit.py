"""T-250 (G-128): the verify run uses the study order at size/1.5; when the
memory guard refuses it, the finest verify size between size/1.5 and the
study size that fits is used (with a note); when not even the study size
fits, the verify is skipped with a note instead of failing the chain."""

import contextlib
import importlib
import importlib.util
import io
import json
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
from OptiFEM.core import mesh_settings, study as study_mod  # noqa: E402

_spec = importlib.util.spec_from_file_location("run_study_t250_verify",
                                               ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_study)

GIB = 1024 ** 3


def calib(**overrides):
    base = {"k": 6.0, "size": 8.0, "order": 2, "elements": 4000.0,
            "nodes": 1400.0, "wall_time_s": 4.0, "volume_mm3": 300000.0,
            "rows": 3, "source": "synthetic"}
    base.update(overrides)
    return base


def info(available_gb, total_gb=15.0):
    return {"total": int(total_gb * GIB), "available": int(available_gb * GIB)}


def need(size, order=2, c=None):
    c = c or calib()
    return advisor.memory_per_run(advisor.elements_at(size, c), order)[0]


def budget_info(budget_bytes, total_gb=15.0):
    """meminfo whose budget (available - reserve) is budget_bytes."""
    total = int(total_gb * GIB)
    return {"total": total, "available": int(budget_bytes + advisor.reserve_bytes(total))}


class TestVerifyRule(unittest.TestCase):
    def test_study_order_is_kept(self):
        study = {"mesh": {"size": 5.0, "order": 2}}
        self.assertEqual(mesh_settings.verify_mesh(study), {"size": 3.333, "order": 2})
        self.assertEqual(mesh_settings.verify_fallback_mesh(study),
                         {"size": 5.0, "order": 2})
        self.assertEqual(mesh_settings.verify_mesh({"mesh": {"size": 6, "order": 1}}),
                         {"size": 4.0, "order": 1})

    def test_candidates_finest_first_up_to_the_study_size(self):
        self.assertEqual(mesh_settings.verify_candidates({"mesh": {"size": 5, "order": 2}}),
                         [3.333, 3.5, 4.0, 4.5, 5.0])
        self.assertEqual(mesh_settings.verify_candidates({"mesh": {"size": 7.5}}),
                         [5.0, 5.5, 6.0, 6.5, 7.0, 7.5])
        self.assertEqual(mesh_settings.verify_candidates(fine=1.0, base_size=1.2),
                         [1.0, 1.2])

    def test_texts(self):
        self.assertEqual(mesh_settings.verify_limited_text(4.5),
                         "verify mesh limited by memory: 4.5 mm")
        self.assertIn("verify skipped", mesh_settings.verify_skipped_text(
            {"size": 5.0, "order": 2}))
        self.assertIn("5 mm, order 2", mesh_settings.verify_skipped_text(
            {"size": 5.0, "order": 2}))


class TestVerifyFit(unittest.TestCase):
    def test_fits_as_derived(self):
        fit = advisor.verify_fit(5.0, 2, calib(), need(3.333) * 1.01)
        self.assertEqual(fit["size"], 3.333)
        self.assertFalse(fit["limited"])
        self.assertFalse(fit["skipped"])
        self.assertEqual(fit["note"], "")

    def test_limited_to_the_finest_that_fits(self):
        fit = advisor.verify_fit(5.0, 2, calib(), need(4.0) * 1.01)
        self.assertEqual(fit["size"], 4.0)
        self.assertTrue(fit["limited"])
        self.assertEqual(fit["note"], "verify mesh limited by memory: 4 mm")
        self.assertEqual([row["size"] for row in fit["tried"]], [3.333, 3.5, 4.0])
        self.assertEqual([row["fits"] for row in fit["tried"]], [False, False, True])

    def test_order_two_basis_is_used(self):
        # Order 2 needs more than order 1: a budget that fits order 1 at
        # size/1.5 limits the order-2 verify.
        budget = need(3.333, order=1) * 1.01
        self.assertLess(budget, need(3.333, order=2))
        self.assertFalse(advisor.verify_fit(5.0, 1, calib(order=1), budget)["limited"])
        self.assertTrue(advisor.verify_fit(5.0, 2, calib(), budget)["limited"]
                        or advisor.verify_fit(5.0, 2, calib(), budget)["skipped"])

    def test_skipped_when_not_even_the_study_size_fits(self):
        fit = advisor.verify_fit(5.0, 2, calib(), need(5.0) * 0.9)
        self.assertIsNone(fit["size"])
        self.assertTrue(fit["skipped"])
        self.assertIn("verify skipped", fit["note"])
        self.assertEqual(fit["tried"][-1]["size"], 5.0)


class TestLaunchPlan(unittest.TestCase):
    def test_verify_never_refuses_the_launch(self):
        c = calib()
        plan = advisor.memory_plan(5.0, 2, 1, calib=c, include_verify=True,
                                   info=budget_info(need(4.5) * 1.01))
        self.assertFalse(plan["refuse"])
        self.assertEqual(plan["verify_order"], 2)
        self.assertEqual(plan["verify_size"], 4.5)
        self.assertEqual(plan["verify_requested_size"], 3.333)
        self.assertIn("verify mesh limited by memory: 4.5 mm", plan["message"])
        self.assertEqual(plan["verify_workers"], 1)

    def test_hint_is_for_the_doe_mesh(self):
        c = calib()
        plan = advisor.memory_plan(5.0, 2, 1, calib=c, include_verify=True,
                                   info=budget_info(need(5.0) * 0.9))
        self.assertTrue(plan["refuse"])
        self.assertGreater(plan["fit_size_mm"], 5.0)
        self.assertLessEqual(need(plan["fit_size_mm"]), need(5.0) * 0.9)


class TestChoice(unittest.TestCase):
    def setUp(self):
        self.study = {"mesh": {"size": 5.0, "order": 2},
                      "parts": [{"name": "Body", "volume_mm3": 300000.0}]}
        self.tmp = Path(tempfile.mkdtemp(prefix="t250-verify-"))
        self.saved = dict(run_study._MEMORY)

    def tearDown(self):
        run_study._MEMORY.clear()
        run_study._MEMORY.update(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def choice(self, budget, overcommit=False):
        run_study._MEMORY.update({"allow_overcommit": overcommit, "root": str(self.tmp)})
        volumes = advisor.volume_basis(
            300000.0, [{"volume_mm3": 300000.0, "hash": "h", "values": {"A": 1.0}}],
            source="planned samples")
        # The module _verify_mesh_choice imports now (other tests reload it).
        core_runner = importlib.import_module("OptiFEM.core.runner")
        with mock.patch.object(core_runner, "stage_calibration",
                               return_value=calib()), \
                mock.patch.object(core_runner, "design_volumes",
                                  return_value=volumes), \
                mock.patch.object(run_study, "_base_document", return_value=None):
            return run_study._verify_mesh_choice(self.study, self.tmp / "study.json",
                                                 [{"A": 1.0}], self.tmp / "verify",
                                                 info=budget_info(budget))

    def test_measured_basis_limits_the_verify(self):
        choice = self.choice(need(4.0) * 1.01)
        self.assertEqual(choice["mesh"], {"size": 4.0, "order": 2})
        self.assertEqual(choice["requested"], {"size": 3.333, "order": 2})
        self.assertTrue(choice["limited"])
        self.assertEqual(choice["note"], "verify mesh limited by memory: 4 mm")

    def test_fits(self):
        choice = self.choice(need(3.333) * 1.5)
        self.assertEqual(choice["mesh"], {"size": 3.333, "order": 2})
        self.assertFalse(choice["limited"] or choice["skipped"])

    def test_skip(self):
        choice = self.choice(need(5.0) * 0.5)
        self.assertIsNone(choice["mesh"])
        self.assertTrue(choice["skipped"])

    def test_overcommit_keeps_the_derived_mesh(self):
        choice = self.choice(1, overcommit=True)
        self.assertEqual(choice["mesh"], {"size": 3.333, "order": 2})


def fake_fea(calls):
    def run(study, study_path, values_list, workdir, workers, mesh_override=None):
        calls.append({"workdir": str(workdir), "mesh_override": mesh_override})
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


class TestOptimizeVerifyChoice(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t250-opt-"))
        self.study_path = self.tmp / "study.json"
        data = study_mod.empty_study("t250", "model.FCStd")
        data["parameters"] = [
            {"id": "A", "label": "A", "type": "continuous", "unit": "mm",
             "min": 1.0, "max": 3.0, "value": 2.0,
             "binding": {"kind": "property", "object": "Body", "property": "Length"}}]
        data["parts"] = [{"name": "Body", "material": "Steel"}]
        data["mesh"] = {"size": 6.0, "order": 2}
        data["optimization"] = {"limits": {"max_displacement_mm": 5.0,
                                           "max_stress_mpa": 30.0}}
        self.study_path.write_text(json.dumps(data, indent=2) + "\n")
        mesh_settings.clear_override()

    def tearDown(self):
        mesh_settings.clear_override()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def optimize(self, choice):
        calls = []
        workdir = self.tmp / "wd"
        out = io.StringIO()
        with mock.patch.object(run_study, "_run_fea", side_effect=fake_fea(calls)), \
                mock.patch.object(run_study, "_verify_mesh_choice", return_value=choice), \
                mock.patch.object(run_study.runner, "cli_path", return_value="freecadcmd"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = run_study.main(["--study", str(self.study_path), "--optimize",
                                   "--optimize-samples", "6", "--optimize-workers", "1",
                                   "--selection", "direct", "--workdir", str(workdir)])
        artifact = json.loads((workdir / "optimization.json").read_text())
        return code, artifact, calls, out.getvalue()

    def test_limited_verify_is_recorded(self):
        choice = {"mesh": {"size": 5.0, "order": 2}, "requested": {"size": 4.0, "order": 2},
                  "limited": True, "skipped": False,
                  "note": "verify mesh limited by memory: 5 mm", "tried": []}
        code, artifact, calls, text = self.optimize(choice)
        self.assertEqual(code, 0, text)
        self.assertEqual(calls[-1]["mesh_override"], {"size": 5.0, "order": 2})
        self.assertEqual(artifact["verify_mesh"], {"size": 5.0, "order": 2})
        self.assertEqual(artifact["verify_mesh_requested"], {"size": 4.0, "order": 2})
        self.assertEqual(artifact["verify_mesh_note"], "verify mesh limited by memory: 5 mm")
        self.assertIn("verify mesh limited by memory: 5 mm", text)

    def test_skipped_verify_does_not_fail_the_chain(self):
        choice = {"mesh": None, "requested": {"size": 4.0, "order": 2},
                  "limited": False, "skipped": True,
                  "note": mesh_settings.verify_skipped_text({"size": 6.0, "order": 2}),
                  "tried": []}
        code, artifact, calls, text = self.optimize(choice)
        self.assertEqual(code, 0, text)
        self.assertEqual([c for c in calls if "verify" in c["workdir"]], [])
        self.assertEqual(artifact["status"], "passed")
        self.assertTrue(artifact["verify_skipped"])
        self.assertFalse(artifact["chosen"]["verified"])
        self.assertIn("verify skipped", artifact["note"])
        self.assertIn("verify skipped", artifact["verify_mesh_note"])


if __name__ == "__main__":
    unittest.main()


class TestOffloadPlan(unittest.TestCase):
    """The offload resource plan limits (or skips) the verify phase."""

    def setUp(self):
        from tests.unit import test_auto_resources as auto
        self.auto = auto
        self.case = auto.PlanCase("run")
        self.case.setUp()

    def tearDown(self):
        self.case.tearDown()

    def plan(self, budget_bytes):
        offload = importlib.import_module("OptiFEM.core.offload")
        total = 64 * GIB
        info = {"total": total,
                "available": int(budget_bytes + advisor.reserve_bytes(total))}

        def per_run(elements, order=1, *args, **kwargs):
            return int(elements * 1000), "fake basis"
        with mock.patch("OptiFEM.core.mesh_advisor.memory_per_run", side_effect=per_run):
            payload = offload.resource_plan(
                self.auto.job_for(self.case.study, ("optimize",)), self.case.study,
                cores=12, info=info, volumes=self.case.volumes)
        return {item["phase"]: item for item in payload["stages"]}

    def doe_and_verify_bytes(self):
        stages = self.plan(10 ** 15)
        return stages["optimize DOE/infill"], stages["optimize verify"]

    def test_limited_verify(self):
        doe, verify = self.doe_and_verify_bytes()
        self.assertFalse(verify["refuse"])
        budget = (doe["per_run_bytes"] + verify["per_run_bytes"]) // 2
        stages = self.plan(budget)
        verify2 = stages["optimize verify"]
        self.assertFalse(verify2["refuse"])
        self.assertGreater(verify2["size"], verify["size"])
        self.assertIn("verify mesh limited by memory", verify2["verify_note"])
        self.assertLessEqual(verify2["size"], doe["size"])

    def test_skipped_verify(self):
        doe, _verify = self.doe_and_verify_bytes()
        stages = self.plan(doe["per_run_bytes"] // 2)
        self.assertTrue(stages["optimize DOE/infill"]["refuse"])
        self.assertTrue(stages["optimize verify"].get("skipped"))
        self.assertFalse(stages["optimize verify"]["refuse"])
