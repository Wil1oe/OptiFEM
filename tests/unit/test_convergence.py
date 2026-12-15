"""T-238 (F-03): mesh convergence check and per-part yield / FOS.

Hermetic: no FreeCAD, no solver. The convergence stage runs with the T-235
fake worker (results written from the level's mesh size), a fake memory
guard where the plan selection is tested, and fake launchers for the Run tab.
"""

import contextlib
import io
import json
import math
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

from tests.envguard import fake_meminfo  # noqa: E402
from tests.unit import test_fresh_start_resume as t235  # noqa: E402
from tests.unit.test_resume_honest_status import GuiCase, _qt_available  # noqa: E402


def _mods():
    global conv, materials, extract, mesh_advisor, report, run_study, run_tab, \
        study_db, constraints_panel
    conv = importlib.import_module("OptiFEM.core.convergence")
    materials = importlib.import_module("OptiFEM.core.materials")
    extract = importlib.import_module("OptiFEM.core.extract")
    mesh_advisor = importlib.import_module("OptiFEM.core.mesh_advisor")
    report = importlib.import_module("OptiFEM.core.report")
    run_study = importlib.import_module("OptiFEM.cli.run_study")
    run_tab = importlib.import_module("OptiFEM.gui.run_tab")
    study_db = importlib.import_module("OptiFEM.core.study_db")
    constraints_panel = importlib.import_module("OptiFEM.gui.constraints_panel")


_mods()

TABLE = ("# optifem-units: stress=MPa density=kg/m3\n"
         "name,E,nu,E1,E2,E3,nu12,nu13,nu23,G12,G13,G23,density,yield\n"
         "Bamboo_Moso,12000,0.30,,,,,,,,,,630,45\n"
         "Hardwood Ash or Iroko (Plug),12000,0.30,,,,,,,,,,700,40\n"
         "Ortho,,,1,1,1,0.3,0.3,0.3,1,1,1,500,\n")


def two_part_study(**extra):
    study = {"parts": [{"name": "Body", "material": "Bamboo_Moso"},
                       {"name": "Body001", "material": "Hardwood Ash or Iroko (Plug)"}],
             "materials_file": "materials.csv",
             "optimization": {"limits": {"max_displacement_mm": 3.75,
                                         "max_stress_mpa": 22.5}}}
    study.update(extra)
    return study


class TmpCase(unittest.TestCase):
    def setUp(self):
        _mods()
        self.tmp = Path(tempfile.mkdtemp(prefix="t238-"))
        (self.tmp / "materials.csv").write_text(TABLE)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------- per-part yield
class TestPartYields(TmpCase):
    def test_table_yield_per_part_and_governing_part(self):
        out = materials.part_yields(two_part_study(), self.tmp)
        self.assertEqual(out["source"], "table")
        self.assertEqual([(p["part"], p["yield_mpa"]) for p in out["parts"]],
                         [("Body", 45.0), ("Body001", 40.0)])
        self.assertEqual(out["governing"], {"part": "Body001",
                                            "material": "Hardwood Ash or Iroko (Plug)",
                                            "yield_mpa": 40.0})

    def test_study_level_keys_override_every_part(self):
        for key, study in (
                ("study.yield_mpa", two_part_study(yield_mpa=30)),
                ("material.yield_mpa", two_part_study(material={"yield_mpa": 31})),
                ("optimization.limits.yield_mpa", two_part_study(optimization={
                    "limits": {"yield_mpa": 32}}))):
            out = materials.part_yields(study, self.tmp)
            self.assertEqual(out["source"], "override", key)
            self.assertEqual(out["override"]["key"], key)
            self.assertEqual({p["yield_mpa"] for p in out["parts"]},
                             {out["override"]["value"]})

    def test_part_without_yield_is_named_and_others_still_count(self):
        study = two_part_study()
        study["parts"][1]["material"] = "Ortho"
        out = materials.part_yields(study, self.tmp)
        self.assertEqual(out["parts"][1]["reason"],
                         "FOS skipped for Body001: no yield in materials table")
        self.assertEqual(out["governing"]["part"], "Body")

    def test_constraints_panel_shares_the_governing_rule(self):
        study = two_part_study()
        limit = constraints_panel.yield_limit(study, self.tmp, fos=2.0)
        lowest = materials.part_yields(study, self.tmp)["governing"]
        self.assertTrue(limit["ok"], limit)
        self.assertEqual(limit["governing"], lowest["material"])
        self.assertAlmostEqual(limit["value"], lowest["yield_mpa"] / 2.0)
        self.assertEqual(constraints_panel.used_materials(study),
                         ["Bamboo_Moso", "Hardwood Ash or Iroko (Plug)"])


class TestFosByPart(TmpCase):
    def test_fos_per_part_and_minimum_with_governing_part(self):
        yields = materials.part_yields(two_part_study(), self.tmp)
        fos = materials.fos_by_part(yields, {"Body": 9.0, "Body001": 16.0})
        self.assertAlmostEqual(fos["parts"][0]["fos"], 5.0)
        self.assertAlmostEqual(fos["parts"][1]["fos"], 2.5)
        self.assertEqual(fos["min"]["part"], "Body001")
        self.assertIn("min FOS 2.5 (Body001", fos["text"])

    def test_one_part_missing_a_yield(self):
        study = two_part_study()
        study["parts"][0]["material"] = "Ortho"
        yields = materials.part_yields(study, self.tmp)
        fos = materials.fos_by_part(yields, {"Body": 9.0, "Body001": 16.0})
        self.assertIsNone(fos["parts"][0]["fos"])
        self.assertEqual(fos["min"]["part"], "Body001")
        self.assertIn("FOS skipped for Body: no yield in materials table", fos["text"])

    def test_overall_peak_used_when_parts_have_no_peak(self):
        yields = materials.part_yields(two_part_study(), self.tmp)
        fos = materials.fos_by_part(yields, {}, overall=20.0)
        self.assertEqual({p["peak_source"] for p in fos["parts"]}, {"overall"})
        self.assertAlmostEqual(fos["min"]["fos"], 2.0)


# ------------------------------------------------- per-part peak stress
DECK = """*NODE
1, 0, 0, 0
2, 1, 0, 0
3, 0, 1, 0
4, 0, 0, 1
5, 1, 1, 1
11, 0, 0, 2
12, 1, 0, 2
13, 0, 1, 2
14, 0, 0, 3
*ELEMENT, TYPE=C3D4, ELSET=EALL
1, 1, 2, 3, 4
2, 2, 3, 4, 5
10, 11, 12, 13, 14
*ELSET, ELSET=A
1, 2
*ELSET, ELSET=B
10
*SOLID SECTION, ELSET=A, MATERIAL=MatA
*SOLID SECTION, ELSET=B, MATERIAL=MatB
*SURFACE, NAME=CT_1_MASTER, TYPE=ELEMENT
1, S2
*SURFACE, NAME=CT_1_SLAVE, TYPE=ELEMENT
10, S1
*CONTACT PAIR, INTERACTION=I, TYPE=SURFACE TO SURFACE
CT_1_SLAVE, CT_1_MASTER
*STEP
*BOUNDARY
14, 1, 3, 0
*CLOAD
5, 3, -1
*END STEP
"""


def sigma(value):
    return [value, 0.0, 0.0, 0.0, 0.0, 0.0]


class TestPartStress(unittest.TestCase):
    def setUp(self):
        _mods()
        self.deck = extract.parse_deck(DECK)

    def test_peak_per_part_from_part_elsets(self):
        info = extract.part_stress({1: sigma(3), 5: sigma(7), 12: sigma(4),
                                    14: sigma(1)}, self.deck)
        self.assertAlmostEqual(info["parts"]["A"]["max_mpa"], 7.0)
        self.assertAlmostEqual(info["parts"]["B"]["max_mpa"], 4.0)
        self.assertEqual(info["parts"]["A"]["material"], "MatA")
        self.assertEqual(info["max"]["part"], "A")

    def test_location_contact_support_load(self):
        contact = extract.contact_nodes(self.deck)
        # S2 of element 1 is nodes 1, 4, 2; S1 of element 10 is 11, 12, 13.
        self.assertEqual(contact, {1, 2, 4, 11, 12, 13})
        self.assertEqual(extract.stress_location(self.deck, 14), "fixed support")
        self.assertEqual(extract.stress_location(self.deck, 5), "load")
        # Node 1 is on the contact face and on free faces of element 1.
        self.assertEqual(extract.stress_location(self.deck, 1), "contact edge")
        info = extract.part_stress({1: sigma(9), 12: sigma(2)}, self.deck)
        self.assertTrue(info["max"]["on_contact"])
        compact = extract.compact_part_stress(info)
        self.assertEqual(set(compact["max_stress_by_part_mpa"]), {"A", "B"})
        self.assertEqual(compact["max_stress_location"]["location"], "contact edge")


# ------------------------------------------------------------- maths
class TestRichardson(unittest.TestCase):
    def setUp(self):
        _mods()

    def test_equal_ratio_known_order_and_limit(self):
        sizes = [8.0, 8.0 / 1.5, 8.0 / 2.25]
        values = [10.0 + 2.0 * h ** 1.5 for h in sizes]
        out = conv.richardson(values, sizes, order=1)
        self.assertEqual(out["kind"], "monotone")
        self.assertAlmostEqual(out["p"], 1.5, places=9)
        self.assertAlmostEqual(out["extrapolated"], 10.0, delta=1e-6)
        r = 1.5
        expected_gci = conv.FS * abs((values[2] - values[1]) / values[2]) / (r ** 1.5 - 1)
        self.assertAlmostEqual(out["gci"], expected_gci, places=9)

    def test_rounded_level_sizes_still_exact(self):
        sizes = conv.level_sizes(8, 1.5)
        self.assertEqual(sizes, [8.0, 5.333333, 3.555556])
        values = [3.0 + 0.4 * h ** 2 for h in sizes]
        out = conv.richardson(values, sizes, order=1)
        self.assertAlmostEqual(out["extrapolated"], 3.0, delta=1e-6)

    def test_unequal_ratios_general_form(self):
        sizes = [6.0, 4.6, 3.6]
        values = [5.0 + 0.3 * h ** 1.2 for h in sizes]
        out = conv.richardson(values, sizes, order=1)
        self.assertAlmostEqual(out["p"], 1.2, places=6)
        self.assertAlmostEqual(out["extrapolated"], 5.0, delta=1e-6)

    def test_p_is_clamped_to_twice_the_order(self):
        sizes = [8.0, 8.0 / 1.5, 8.0 / 2.25]
        values = [1.0 + 0.01 * h ** 3 for h in sizes]
        out = conv.richardson(values, sizes, order=1)
        self.assertAlmostEqual(out["p_raw"], 3.0, places=6)
        self.assertEqual(out["p"], 2.0)

    def test_non_monotone_is_inconclusive(self):
        item = conv.assess(conv.QUANTITIES[0], [1.0, 1.2, 1.1],
                           [8.0, 5.33, 3.56], 1, limit=3.75)
        self.assertEqual(item["status"], "inconclusive")
        self.assertIsNone(item["delta_pct"])
        self.assertIn("oscillating", item["text"])

    def test_divergent_is_singular_without_a_percentage(self):
        stress = conv.QUANTITIES[2]
        item = conv.assess(stress, [10.0, 12.0, 15.0], [8.0, 5.333, 3.556], 1,
                           limit=22.5)
        self.assertEqual(item["status"], "singular")
        self.assertEqual(item["text"], conv.SINGULAR_TEXT)
        self.assertIsNone(item["delta_pct"])
        self.assertIsNone(item["gci_pct"])
        self.assertIsNone(item["extrapolated"])
        # p below the clamp (slow creep) is singular too.
        sizes = [8.0, 8.0 / 1.5, 8.0 / 2.25]
        slow = [20.0 - 3.0 * h ** 0.3 for h in sizes]
        self.assertEqual(conv.assess(stress, slow, sizes, 1, 22.5)["status"], "singular")
        line = conv.results_line({"targets": [{"name": "optimum", "quantities": [item],
                                               "location": {"location": "contact"}}]})
        self.assertIn("stress singular (contact)", line)
        self.assertNotIn("%", line)

    def test_tolerance_margin_rule(self):
        self.assertEqual(conv.tolerance(10.0, None)[0], 0.05)
        # 17 MPa of 22.5: margin 32% -> 1/3 is 10.8% -> 5% wins.
        self.assertAlmostEqual(conv.tolerance(17.0, 22.5)[0], 0.05)
        # 21 MPa of 22.5: margin 7.1% -> tolerance 2.38%.
        allowed, margin = conv.tolerance(21.0, 22.5)
        self.assertAlmostEqual(allowed, (1.5 / 21.0) / 3.0)
        sizes = [8.0, 8.0 / 1.5, 8.0 / 2.25]
        # Converging to 20.0: fine-to-extrapolated 1.26%; 20.5 MPa leaves a
        # 1.2% margin -> tolerance 0.41% -> flagged.
        values = [20.0 + 0.02 * h ** 2 for h in sizes]
        item = conv.assess(conv.QUANTITIES[2], values, sizes, 1, limit=20.5)
        self.assertEqual(item["status"], "not converged", item)
        self.assertTrue(any("exceeds the tolerance" in flag for flag in item["flags"]))
        # The same relative change far from the limit is converged.
        item = conv.assess(conv.QUANTITIES[2], values, sizes, 1, limit=60.0)
        self.assertEqual(item["status"], "converged")

    def test_constraint_flip_is_flagged(self):
        sizes = [8.0, 8.0 / 1.5, 8.0 / 2.25]
        # Fails the 22.5 MPa limit on the two coarse levels, passes on the fine.
        values = [22.9, 22.6, 22.47]
        item = conv.assess(conv.QUANTITIES[2], values, sizes, 1, limit=22.5)
        self.assertEqual(item["status"], "not converged")
        self.assertTrue(any("flips" in flag for flag in item["flags"]), item["flags"])

    def test_constant_mass_converged_and_changing_mass_flagged(self):
        sizes = [8.0, 5.33, 3.56]
        mass = conv.QUANTITIES[1]
        self.assertEqual(conv.assess(mass, [0.14, 0.14, 0.14], sizes, 1)["status"],
                         "converged")
        item = conv.assess(mass, [0.14, 0.141, 0.142], sizes, 1)
        self.assertEqual(item["status"], "not converged")
        self.assertIn("expected constant", item["flags"][0])

    def test_target_verdicts_and_recommendation(self):
        sizes = [8.0, 8.0 / 1.5, 8.0 / 2.25]
        disp = [1.0 + 0.001 * h ** 2 for h in sizes]
        levels = [{"max_displacement_mm": d, "mass_kg": 0.2, "max_stress_mpa": s,
                   "min_fos": 45.0 / s} for d, s in zip(disp, [10.0, 12.0, 15.0])]
        target = conv.assess_target("optimum", levels, sizes, 1,
                                    {"max_displacement_mm": 3.75,
                                     "max_stress_mpa": 22.5, "required_fos": 2.0})
        self.assertEqual(target["verdict"], "singular-only")
        missing = conv.assess_target("baseline", [levels[0], None, levels[2]], sizes, 1,
                                     {}, levels_ok=False)
        self.assertEqual(missing["verdict"], "inconclusive")
        advice = conv.recommendation([target], finest={"size": 3.556, "order": 1},
                                     location="at the contact")
        self.assertEqual(advice["verdict"], "singular-only")
        self.assertIn("no converged value", advice["text"])
        flagged = dict(target, verdict="not converged")
        advice = conv.recommendation([flagged], finest={"size": 3.556, "order": 1},
                                     finalists=7, per_run_s=120.0, workers=2)
        self.assertEqual(advice["finalists"], 5)
        self.assertAlmostEqual(advice["cost_s"], 360.0)
        self.assertIn("Mesh Apply", advice["text"])
        self.assertIn("3.556 mm, order 1", advice["text"])
        self.assertFalse(advice["applied"])


# ------------------------------------------------------- plan (guard)
def fake_guard(threshold):
    """memory_plan stand-in: sizes below `threshold` mm are refused."""
    def plan(size, order, workers, calib=None, volume_mm3=None, info=None,
             contact=False, volume_info=None, **_kw):
        refuse = float(size) < threshold
        return {"available": True, "refuse": refuse, "reduced": False,
                "workers": 0 if refuse else workers, "probe": False,
                "elements": int(8.5 * 2.0e5 / float(size) ** 3),
                "per_run_bytes": int(2e9 / float(size)), "memory_source": "measured",
                "message": "refused at %g" % size if refuse else "memory ok",
                "fit_size_mm": threshold}
    return plan


class TestConvergencePlan(unittest.TestCase):
    def setUp(self):
        _mods()

    def plan(self, threshold, **kwargs):
        calib = {"k": 8.5, "size": 6.0, "order": 2, "elements": 20000,
                 "wall_time_s": 200.0, "volume_mm3": 2.0e5, "rows": 10}
        with mock.patch.object(mesh_advisor, "memory_plan", side_effect=fake_guard(threshold)):
            return mesh_advisor.convergence_plan(6.0, 2, ratio=1.5, levels=3, targets=2,
                                                 workers=2, calib=calib,
                                                 info={"total": 1, "available": 1},
                                                 **kwargs)

    def test_requested_ratio_when_the_finest_level_fits(self):
        plan = self.plan(1.0)
        self.assertFalse(plan["ratio_limited"])
        self.assertEqual([level["size"] for level in plan["levels"]],
                         [6.0, 4.0, 2.666667])
        self.assertEqual({level["order"] for level in plan["levels"]}, {2})
        self.assertTrue(plan["levels"][-1]["probe_first"])
        self.assertIsNotNone(plan["total_s"])
        self.assertIn("Convergence plan: 6 / 4 / 2.67 mm order 2", plan["cost_line"])

    def test_ratio_limited_by_memory(self):
        plan = self.plan(3.6)
        self.assertTrue(plan["ok"])
        self.assertTrue(plan["ratio_limited"])
        self.assertAlmostEqual(plan["ratio"], 1.29)
        self.assertGreaterEqual(plan["levels"][-1]["size"], 3.6)
        self.assertEqual(plan["note"], "finest level limited by memory (ratio 1.29)")
        self.assertIn("finest level limited by memory (ratio 1.29)", plan["cost_line"])
        self.assertEqual({level["order"] for level in plan["levels"]}, {2})
        lines = mesh_advisor.convergence_plan_lines(plan)
        self.assertTrue(any(line.startswith("L3") for line in lines))

    def test_refused_with_the_sizes_that_fit(self):
        plan = self.plan(5.0)
        self.assertTrue(plan["refuse"])
        self.assertIsNone(plan["ratio"])
        self.assertIn("ratio 1.15", plan["message"])
        self.assertIn("sizes that fit", plan["message"])
        self.assertEqual(run_tab.convergence_cost_text(plan)[:30],
                         "Start refused (memory): conver")


# ------------------------------------------------------ stage (fakes)
def write_level(variant, size, order=1):
    """Fake worker output whose numbers depend on the level size: the
    displacement converges (p = 2), the peak stress grows (singular), mass
    is constant."""
    variant = Path(variant)
    run = variant / "run"
    run.mkdir(parents=True, exist_ok=True)
    job = json.loads((variant / "job.json").read_text())
    (run / "Block.msh").write_text(t235.MSH)
    (run / "job.frd").write_text(t235.FRD % {"scale": 1.0})
    (run / "job.dat").write_text("forces\n")
    h = float(size)
    payload = {"status": "ok",
               "mesh": {"mesh_size": h, "mesh_order": order, "elements": int(4000 / h ** 3 * 100)},
               "results": {"mass_kg": 0.25, "max_displacement_mm": 1.0 + 0.001 * h * h,
                           "max_stress_mpa": 10.0 + 8.0 / h,
                           "max_stress_by_part_mpa": {"Block": 10.0 + 8.0 / h},
                           "max_stress_location": {"part": "Block", "node": 7,
                                                   "xyz": [1, 1, 1],
                                                   "location": "contact edge",
                                                   "on_contact": True}},
               "outputs": {"job.frd": (run / "job.frd").stat().st_size,
                           "job.dat": (run / "job.dat").stat().st_size},
               "complete": True}
    for key in ("result_signature", "run_token"):
        if job.get(key):
            payload[key] = job[key]
    (run / "result.json").write_text(json.dumps(payload))


class ConvergeCase(t235.OptimizeCase):
    def setUp(self):
        super().setUp()
        _mods()
        study = self.study()
        study["optimization"] = {"limits": {"max_displacement_mm": 3.75,
                                            "max_stress_mpa": 22.5}}
        self.study_path.write_text(json.dumps(study))
        self.doe = self.workdir / "doe"
        self.run_fea(self.VALUES, self.doe, resume=False)
        signature = self.sig()["signature"]
        (self.workdir / "optimization.json").write_text(json.dumps({
            "status": "passed", "selection_mode": "direct", "feasible_count": 4,
            "verify_mesh": {"size": 5.333, "order": 1},
            "stores": [{"path": "doe", "phase": "doe", "signature": signature,
                        "mesh": {"size": 8.0, "order": 1},
                        "hashes": [study_db.canonical_hash(v) for v in self.VALUES]}],
            "chosen": {"values": self.VALUES[2], "mass_kg": 0.25}}))

    def converge(self, resume=False, plan=None):
        launched = []
        plan = list(plan or [])
        workdir = self.workdir

        def fake_run_one(command, job_path, variant_dir, timeout, guard=None,
                         registry=None, stub=False):
            index = len(launched)
            job = json.loads((Path(variant_dir) / "job.json").read_text())
            launched.append((Path(variant_dir).parent.parent.name, job["mesh"]["size"]))
            if index < len(plan) and plan[index] == "kill":
                t235.write_killed(variant_dir)
                t235.runner.write_stop_flag(workdir)
                return {"returncode": -9, "timed_out": False, "wall_time": 0.1,
                        "peak_rss": 0, "log": "killed", "oom": False}
            write_level(variant_dir, job["mesh"]["size"])
            return {"returncode": 0, "timed_out": False, "wall_time": 2.0,
                    "peak_rss": 300 * 1024 * 1024, "log": "", "oom": False}

        core_runner = importlib.import_module("OptiFEM.core.runner")
        saved = dict(run_study._MEMORY)
        stopped = None
        log = ""
        try:
            with fake_meminfo(), \
                    mock.patch.object(core_runner, "_run_one", side_effect=fake_run_one), \
                    mock.patch.object(core_runner, "cli_command", return_value=["x"]), \
                    mock.patch.object(core_runner, "cli_path", return_value="x"):
                try:
                    _code, log = t235.quiet(run_study.converge_study, self.study_path,
                                            self.workdir, workers=2, resume=resume)
                except SystemExit as exc:
                    stopped = str(exc)
        finally:
            run_study._MEMORY.clear()
            run_study._MEMORY.update(saved)
        payload = None
        path = self.workdir / "convergence.json"
        if path.is_file():
            payload = json.loads(path.read_text())
        return {"launched": launched, "stopped": stopped, "payload": payload, "log": log}


class TestConvergenceStage(ConvergeCase):
    def test_levels_targets_verdicts_and_isolation(self):
        out = self.converge()
        self.assertIsNone(out["stopped"], out["log"])
        payload = out["payload"]
        self.assertEqual(payload["schema"], conv.SCHEMA)
        self.assertEqual([level["size"] for level in payload["levels"]],
                         [8.0, 5.333333, 3.555556])
        self.assertEqual({level["order"] for level in payload["levels"]}, {1})
        self.assertEqual([t["name"] for t in payload["targets"]], ["optimum", "baseline"])
        self.assertEqual(len(out["launched"]), 6)
        # Probe first on the finest level: one run alone, then the other.
        self.assertIn("probe first", out["log"])
        optimum = payload["targets"][0]
        by_key = {item["key"]: item for item in optimum["quantities"]}
        self.assertEqual(by_key["max_displacement_mm"]["status"], "converged")
        self.assertEqual(by_key["mass_kg"]["status"], "converged")
        self.assertEqual(by_key["max_stress_mpa"]["status"], "singular")
        self.assertEqual(by_key["max_stress_mpa:Block"]["status"], "singular")
        self.assertEqual(optimum["verdict"], "singular-only")
        self.assertEqual(optimum["location"]["location"], "contact edge")
        self.assertIn(conv.SINGULAR_TEXT, optimum["singular_note"])
        self.assertEqual(payload["overall"]["verdict"], "singular-only")
        self.assertIn("order 1", payload["verify_order_note"] or "order 1")
        # Signature isolation: export and the surrogate never see the levels.
        scope = run_study.export_scope(self.workdir)
        self.assertTrue(scope["rows"])
        self.assertFalse([row for row in scope["rows"]
                          if row["store"].startswith("convergence")])
        self.assertTrue(run_study._excluded_store("convergence/L1-8mm"))
        levels = sorted((self.workdir / "convergence").iterdir())
        self.assertEqual(len(levels), 3)
        signatures = [level["signature"] for level in payload["levels"]]
        self.assertEqual(len(set(signatures)), 3)
        # L1 is the study mesh: same signature as the DOE (T-233), but its own
        # store, so the rows never mix; the finer levels have their own.
        self.assertEqual(signatures[0], self.sig()["signature"])
        self.assertNotIn(self.sig()["signature"], signatures[1:])
        self.assertEqual(t235.runner.phase_of(levels[0]), "convergence")
        self.assertIn("Convergence: displacement", conv.results_line(payload))

    def test_stop_then_resume_runs_only_the_missing_levels(self):
        # Level 1 (2 runs) finishes, level 2's second run is killed by Stop.
        first = self.converge(plan=["ok", "ok", "ok", "kill"])
        self.assertIn("stopped by user", first["stopped"] or "")
        self.assertFalse((self.workdir / "convergence.json").exists())
        second = self.converge(resume=True)
        self.assertIsNone(second["stopped"], second["log"])
        sizes = [size for _store, size in second["launched"]]
        # Only the killed level-2 run and the two level-3 runs run again.
        self.assertEqual(len(sizes), 3, second["launched"])
        self.assertNotIn(8.0, sizes)
        self.assertEqual(sizes.count(3.555556), 2)
        self.assertEqual(second["payload"]["overall"]["verdict"], "singular-only")

    def test_no_optimum_refuses_with_one_line(self):
        (self.workdir / "optimization.json").write_text(json.dumps({"status": "failed"}))
        with self.assertRaises(SystemExit) as caught:
            run_study.converge_targets(self.study(), self.workdir)
        self.assertIn("cannot start: no chosen optimum", str(caught.exception))

    def test_plan_only_json_solves_nothing(self):
        argv = ["--study", str(self.study_path), "--workdir", str(self.workdir),
                "--converge", "--plan-only", "--json", "--workers", "2"]
        with fake_meminfo():
            code, text = t235.quiet(run_study.main, argv)
        self.assertEqual(code, 0, text)
        payload = json.loads(text[text.index("{"):])
        self.assertEqual([level["size"] for level in payload["levels"]],
                         [8.0, 5.333333, 3.555556])
        self.assertEqual([t["name"] for t in payload["targets"]], ["optimum", "baseline"])
        self.assertIn("decision", payload["levels"][0])
        self.assertFalse((self.workdir / "convergence").exists())
        self.assertFalse((self.workdir / "convergence.json").exists())

    def test_overcommit_is_refused(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                run_study.main(["--study", str(self.study_path), "--workdir",
                                str(self.workdir), "--converge",
                                "--allow-memory-overcommit"])

    def test_export_includes_convergence_json_of_this_optimum(self):
        self.converge()
        export = self.tmp / "export"
        export.mkdir()
        info = run_study._export_convergence(self.workdir, export,
                                             {"values": self.VALUES[2]})
        self.assertEqual(info["status"], "included")
        self.assertTrue((export / "convergence.json").is_file())
        stale = run_study._export_convergence(self.workdir, export,
                                              {"values": self.VALUES[0]})
        self.assertEqual(stale["status"], "stale")
        self.assertFalse((export / "convergence.json").exists())


# ------------------------------------------------------------- report
def report_data(convergence=None, yields=True):
    data = {
        "study": {"name": "joint", "schema": "optifem/study/v1",
                  "base_document": "m.FCStd", "parameters": []},
        "manifest": {"workdir": "/tmp/run"}, "optimization": {}, "rows": [],
        "schema": {"columns": []},
        "vtu_manifest": {"order": [], "entries": [],
                         "scalar_range": {"displacement_magnitude": [0.0, 1.0],
                                          "von_mises_stress": [0.0, 1.0]}},
        "optimum": {"source_sha256": "a", "copy_sha256": "b"}, "geometry": {}}
    if convergence is not None:
        data["convergence"] = {"payload": convergence, "path": "x", "stale": False}
    if yields:
        data["yields"] = {"source": "table", "override": None,
                          "parts": [{"part": "Body", "material": "Bamboo_Moso",
                                     "yield_mpa": 45.0},
                                    {"part": "Body001", "material": "Iroko",
                                     "yield_mpa": 45.0}],
                          "governing": {"part": "Body", "material": "Bamboo_Moso",
                                        "yield_mpa": 45.0}}
        data["fos"] = {"optimum": materials.fos_by_part(data["yields"],
                                                        {"Body": 9.0, "Body001": 18.0})}
        data["fos"]["optimum"]["peak_basis"] = "export manifest"
    return data


class TestReportSections(unittest.TestCase):
    def setUp(self):
        _mods()

    def headings(self, data):
        return [section["heading"] for section in
                report.build_report_model(data, [])["sections"]]

    def test_section_absent_without_convergence_json(self):
        headings = self.headings(report_data())
        self.assertNotIn(report.CONVERGENCE_SECTION, headings)
        self.assertIn(report.FOS_SECTION, headings)

    def test_section_present_with_singular_rows(self):
        sizes = [8.0, 5.333333, 3.555556]
        levels = [{"max_displacement_mm": 1 + 0.001 * h * h, "mass_kg": 0.2,
                   "max_stress_mpa": 10 + 8 / h} for h in sizes]
        target = conv.assess_target("optimum", levels, sizes, 1,
                                    {"max_stress_mpa": 22.5}, fos=False)
        payload = {"levels": [{"label": "L%d" % i, "size": h, "order": 1,
                               "status": "done", "elements": {"optimum": 100}}
                              for i, h in enumerate(sizes, 1)],
                   "mesh": {"order": 1}, "ratio": 1.5,
                   "targets": [dict(target, source="optimization.json chosen",
                                    singular_note="no converged value (singular) at "
                                                  "the finest level: x")],
                   "overall": {"text": "singular-only"},
                   "recommendation": {"text": "No mesh change recommended."},
                   "verify_order_note": "The optimize verify mesh runs order 1"}
        model = report.build_report_model(report_data(payload), [])
        section = next(s for s in model["sections"]
                       if s["heading"] == report.CONVERGENCE_SECTION)
        rows = section["tables"][0]["rows"]
        stress = next(row for row in rows if row[0].startswith("max von Mises"))
        self.assertIn(conv.SINGULAR_TEXT, stress)
        self.assertFalse([cell for cell in stress if str(cell).endswith("%")])
        disp = next(row for row in rows if row[0].startswith("max displacement"))
        self.assertTrue(disp[5].endswith("%"))
        self.assertIn("verify mesh runs order 1", " ".join(section["paragraphs"]))
        tex = report._render_section_latex(section)
        self.assertIn("no converged value (singular)", tex)

    def test_fos_section_replaces_the_old_skip(self):
        model = report.build_report_model(report_data(), [])
        section = next(s for s in model["sections"] if s["heading"] == report.FOS_SECTION)
        text = " ".join(section["paragraphs"])
        self.assertIn("min FOS 2.5 (Body001", text)
        self.assertNotIn("set material.yield_mpa", text)
        self.assertEqual(section["table"]["rows"][1][:2], ["optimum", "Body001"])

    def test_paraview_fos_uses_the_governing_part_yield(self):
        seen = {}

        def render_fn(vtu_paths, out_dir, meta=None, binary=None):
            seen.update(meta or {})
            return {"ok": True, "figures": {}, "models": {}, "manifest": [],
                    "skipped": []}
        tmp = Path(tempfile.mkdtemp(prefix="t238-pv-"))
        try:
            info = report._paraview_figures(
                tmp, tmp, report_data(), "auto",
                probe_fn=lambda: {"available": True, "binary": "/x", "probed": []},
                render_fn=render_fn)
            self.assertEqual(seen["yield_mpa"], 45.0)
            self.assertIn("governing Body", seen["yield_key"])
            self.assertIn("FOS = 45 MPa", info["fos_label"])
            info = report._paraview_figures(
                tmp, tmp, dict(report_data(), yields={
                    "parts": [{"part": "Body", "yield_mpa": None,
                               "reason": "FOS skipped for Body: no yield in "
                                         "materials table"}]}), "auto",
                probe_fn=lambda: {"available": True, "binary": "/x", "probed": []},
                render_fn=render_fn)
            reasons = [item["reason"] for item in info["skipped"]]
            self.assertIn("FOS skipped for Body: no yield in materials table", reasons)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestReportDerivedPeaks(TmpCase):
    """An export written before T-238 has no per-part peaks: the report
    derives them from the VTU's own run (moved to the resolved run folder)."""

    def test_peaks_from_the_moved_run_of_the_vtu_store(self):
        stored = "/old/place/run-test"
        workdir = self.tmp / "run-test"
        frd = (" -4  STRESS      6    1\n"
               " -1         5 7.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00 "
               "0.00000E+00 0.00000E+00\n"
               " -1        12 4.00000E+00 0.00000E+00 0.00000E+00 0.00000E+00 "
               "0.00000E+00 0.00000E+00\n -3\n")
        for store, scale in (("doe", "9"), ("verify", "7")):
            run = workdir / store / "variants" / "abc" / "run"
            run.mkdir(parents=True)
            (run / "job.inp").write_text(DECK)
            (run / "job.frd").write_text(frd.replace("7.00000E+00", scale + ".00000E+00"))
        rows = [{"param_hash": "h1", "status": "done", "batch": store,
                 "result_path": "%s/%s/variants/abc/run/result.json" % (stored, store)}
                for store in ("doe", "verify")]
        data = {"manifest": {"workdir": stored},
                "sources": {"workdir": workdir}, "rows": rows,
                "vtu_manifest": {"optimum": {"batch": stored + "/verify"}}}
        peaks, location, how = report._derived_peaks(
            data, {"label": "optimum", "run_hash": "h1"})
        self.assertAlmostEqual(peaks["A"], 7.0)
        self.assertAlmostEqual(peaks["B"], 4.0)
        self.assertIn("verify", how)
        self.assertEqual(location["location"], "load")


class TestResultsCsvFos(TmpCase):
    def test_columns_and_row_values(self):
        columns = [c["name"] for c in run_study._export_columns(
            {"parameters": []}, {"objectives": []},
            [{"name": "stress", "unit": "MPa", "limit": 22.5}])]
        self.assertEqual(columns[columns.index("stress_pass") + 1:
                                 columns.index("stress_pass") + 3],
                         ["min_fos", "fos_governing_part"])
        yields = materials.part_yields(two_part_study(), self.tmp)
        row = {"status": "done", "variant": None,
               "result": {"results": {"max_stress_mpa": 16.0,
                                      "max_stress_by_part_mpa": {"Body": 9.0,
                                                                 "Body001": 16.0}}}}
        fos, part = run_study._row_fos(row, yields)
        self.assertAlmostEqual(fos, 2.5)
        self.assertEqual(part, "Body001")
        self.assertEqual(run_study._row_fos(dict(row, status="failed"), yields), ("", ""))


# ------------------------------------------------------- Run tab logic
class TestConvergenceModeLogic(unittest.TestCase):
    def setUp(self):
        _mods()
        self.tmp = Path(tempfile.mkdtemp(prefix="t238-tab-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mode_stage_and_artifact(self):
        self.assertIn("convergence", run_tab.MODES)
        self.assertEqual(run_tab.stage_of_args(["--converge", "--workers", "2"]),
                         "convergence")
        self.assertEqual(run_tab.CLI_STAGE["convergence"], "convergence")
        self.assertLessEqual(len(run_tab.STAGE_TITLES["convergence"].split()), 3)
        since = time.time() - 1
        self.assertIsNone(run_tab.stage_artifact("convergence", self.tmp, self.tmp, since))
        (self.tmp / "convergence.json").write_text("{}")
        self.assertIsNotNone(run_tab.stage_artifact("convergence", self.tmp,
                                                    self.tmp, since))

    def test_convergence_view_line_tooltip_and_staleness(self):
        payload = {"optimum_hash": study_db.canonical_hash({"a": 1}),
                   "levels": [{"size": 8.0}], "overall": {"verdict": "singular-only"},
                   "targets": [{"name": "optimum", "verdict": "singular-only",
                                "quantities": [
                                    {"key": "max_displacement_mm", "label": "max displacement",
                                     "status": "converged", "delta_pct": 1.2,
                                     "values": [1, 1, 1], "extrapolated": 1.0,
                                     "gci_pct": 0.5},
                                    {"key": "max_stress_mpa", "label": "max von Mises",
                                     "status": "singular", "values": [1, 2, 3]}],
                                "location": {"location": "contact",
                                             "text": "on the contact surface",
                                             "part": "Body001"},
                                "fos": {"min": {"fos": 2.1, "part": "Body001"}}}],
                   "recommendation": {"text": "No mesh change recommended."}}
        (self.tmp / "convergence.json").write_text(json.dumps(payload))
        view = run_tab.convergence_view(self.tmp, {"chosen": {"values": {"a": 1}}})
        self.assertEqual(view["line"], "Convergence: displacement ✓ 1.2% · "
                                       "stress singular (contact) · FOS 2.1 Body001")
        self.assertIn(conv.SINGULAR_TEXT, view["tooltip"])
        stale = run_tab.convergence_view(self.tmp, {"chosen": {"values": {"a": 2}}})
        self.assertTrue(stale["stale"])


# ---------------------------------------------------- Run tab offscreen
@unittest.skipUnless(_qt_available(), "PySide6/PySide2 not importable on this host "
                                      "(the snap run covers the offscreen Run tab)")
class TestRunWidgetConvergence(GuiCase):
    def make(self, plan):
        from OptiFEM.gui import run_widget
        self.widget.timer.stop()
        self.plans = []

        def check(study_path, workdir, settings):
            self.plans.append(dict(settings))
            if isinstance(plan, Exception):
                raise plan
            return plan
        self.widget = run_widget.Run.create(
            None, self.path, self.workdir,
            status_fn=lambda *a, **k: {"state": "running", "done": 0, "total": 1,
                                       "alive": True},
            launcher=self.widget.launcher, stopper=self.widget.stopper,
            memory_info=lambda: {"total": 64 * 1024 ** 3, "available": 48 * 1024 ** 3},
            opener=lambda path: True, converge_check=check)
        self.widget.watch_timer.stop()
        return self.widget

    def test_mode_button_label_and_not_in_chain(self):
        widget = self.make({"levels": []})
        button = widget.mode_buttons["convergence"]
        self.assertEqual(button.text(), "Convergence")
        self.assertIn("memory guard", button.toolTip())
        self.assertNotIn("convergence", widget.CHAIN_STAGES)

    def test_start_shows_the_cost_line_and_launches_converge(self):
        plan = {"refuse": False, "cost_line": "Convergence plan: 8 / 5.33 / 3.56 mm "
                "order 1, 2 target(s) x 3 levels = 6 runs, ~12 min; finest 3.56 mm",
                "levels": [{"label": "L3", "size": 3.556, "memory_text": "1 GB",
                            "decision": "admitted, probe first"}]}
        widget = self.make(plan)
        widget.mode_buttons["convergence"].setChecked(True)
        widget.workers_spin.setValue(4)
        pid = widget.start()
        self.assertIsNotNone(pid)
        args = self.launches[-1][1]
        self.assertIn("--converge", args)
        self.assertEqual(args[args.index("--workers") + 1], "2")
        self.assertIn("Convergence plan: 8 / 5.33 / 3.56 mm", widget.status_label.text())
        self.assertIn("L3 3.556 mm", widget.status_label.toolTip())

    def test_refused_plan_does_not_launch(self):
        widget = self.make({"refuse": True, "message": "convergence refused (memory): "
                            "the finest level is refused even at ratio 1.15"})
        widget.mode_buttons["convergence"].setChecked(True)
        self.assertIsNone(widget.start())
        self.assertEqual(self.launches, [])
        self.assertIn("Start refused (memory)", widget.status_label.text())

    def test_results_line_and_tooltip(self):
        widget = self.make({"levels": []})
        payload = {"levels": [{"size": 8.0}], "overall": {"verdict": "converged"},
                   "targets": [{"name": "optimum", "verdict": "converged",
                                "quantities": [{"key": "max_displacement_mm",
                                                "label": "max displacement",
                                                "status": "converged",
                                                "delta_pct": 0.8, "values": [1, 1, 1],
                                                "extrapolated": 1.0, "gci_pct": 0.1}]}]}
        (self.workdir / "convergence.json").write_text(json.dumps(payload))
        widget.refresh_results()
        self.assertTrue(widget.convergence_label.isVisibleTo(widget.widget))
        self.assertEqual(widget.convergence_label.text(),
                         "Convergence: displacement ✓ 0.8%")
        self.assertIn("max displacement", widget.convergence_label.toolTip())


if __name__ == "__main__":
    unittest.main()
