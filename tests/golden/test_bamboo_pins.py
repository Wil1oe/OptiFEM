"""Golden pins (T-220, G-087) measured on the bamboo-joint fixture.

Reference values live in tests/fixtures/bamboo_joint/golden.json, written once
by tests/fixtures/bamboo_joint/make_golden.py (provenance in the T-220
evidence, golden-provenance.md). This test re-measures them with one small
solve pair (a fixed baseline design and a fixed lighter reference design, at
the fixture mesh) and the real CLI --export; it does not run the journey.
Change golden.json only on purpose.
"""

import csv
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from tests import envguard  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "bamboo_joint"
_spec = importlib.util.spec_from_file_location("bamboo_make", FIXTURE / "make.py")
make = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make)

GOLDEN = make.load_golden()
TOL = GOLDEN["tolerances"]
PINS = GOLDEN["values"]
APPLIED_N = GOLDEN["applied_load_N"]

try:
    import FreeCAD  # noqa: F401
except Exception:
    FreeCAD = None


def _missing():
    absent = [] if FreeCAD is not None else ["FreeCAD"]
    absent += [tool for tool in ("ccx", "gmsh") if shutil.which(tool) is None]
    return absent


MISSING = _missing()
SKIP_REASON = ("bamboo golden pins need FreeCAD, ccx and gmsh (run with "
               "runner/optifem-run tests/run_tests.py --golden); missing: %s"
               % ", ".join(MISSING))
POINTS = ("baseline", "reference")


class TestGoldenReference(unittest.TestCase):
    """The committed reference itself is coherent (runs on any host)."""

    def test_reference_matches_fixture_study(self):
        study = json.loads((FIXTURE / "study.json").read_text(encoding="utf-8"))
        self.assertEqual(PINS["mesh"], study["mesh"])
        self.assertEqual(make.study_limits(study), (3.75, 22.5))
        self.assertEqual(PINS["baseline"]["values"], GOLDEN["baseline_design"])
        self.assertEqual(PINS["reference"]["values"], GOLDEN["reference_design"])
        self.assertEqual(GOLDEN["baseline_design"], make.BASELINE_DESIGN)
        self.assertEqual(GOLDEN["reference_design"], make.REFERENCE_DESIGN)

    def test_reference_cad_mass_is_per_part(self):
        study = json.loads((FIXTURE / "study.json").read_text(encoding="utf-8"))
        for point in POINTS:
            pin = PINS[point]
            expected = make.cad_mass_kg({"results": pin}, study, FIXTURE / "materials.csv")
            self.assertAlmostEqual(pin["mass_cad_kg"], expected, delta=expected * 1e-12)

    def test_reference_has_no_machine_paths(self):
        text = (FIXTURE / "golden.json").read_text(encoding="utf-8")
        for marker in ("/" + "home/", "/" + "snap/", "/" + "tmp/"):
            self.assertNotIn(marker, text)


@unittest.skipIf(bool(MISSING), SKIP_REASON)
class TestBambooPins(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="optifem-bamboo-golden-"))
        cls.paths = make.copy_fixture(cls.tmp / "study")
        cls.study = json.loads(cls.paths["study"].read_text(encoding="utf-8"))
        cls.export_dir = cls.tmp / "study" / "run" / "export"
        cls.error = None
        try:
            cls.measured = make.measure(cls.paths, cls.tmp / "study" / "run",
                                        cls.export_dir)
        except BaseException as exc:  # reported by every test, not as a class error
            # G-137: the memory guard's refusal (its SystemExit escaped
            # 'except Exception' and ended the golden run) is a SKIP.
            skip = envguard.skip_for_guard(exc)
            if skip is not None:
                shutil.rmtree(cls.tmp, ignore_errors=True)
                raise skip from None
            if isinstance(exc, (KeyboardInterrupt, GeneratorExit)):
                raise
            cls.measured = None
            cls.error = "%s: %s" % (type(exc).__name__, exc)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def got(self):
        self.assertIsNone(self.error, self.error)
        return self.measured

    def assertRel(self, value, pin, rel, label):
        self.assertAlmostEqual(value, pin, delta=abs(pin) * rel,
                               msg="%s drifted: %r vs pin %r (tolerance %.1f%%)"
                               % (label, value, pin, rel * 100))

    # -- physics -------------------------------------------------------
    def test_cad_mass_matches_pin(self):
        got = self.got()
        for point in POINTS:
            self.assertRel(got[point]["mass_cad_kg"], PINS[point]["mass_cad_kg"],
                           TOL["mass_rel"], "%s CAD volume x per-part density" % point)

    def test_reported_mass_uses_per_part_density(self):
        # G-092: each part uses its own material. The worker's mass_kg must
        # equal sum(V_part x rho_part), not total volume x mean density.
        # Known defect at T-220: Mod/OptiFEM/worker.py _variant_mass multiplies
        # the total volume by the MEAN part density; this assertion is kept
        # failing on purpose until the worker is fixed.
        got = self.got()
        for point in POINTS:
            self.assertRel(got[point]["mass_kg"], got[point]["mass_cad_kg"],
                           TOL["mass_rel"],
                           "G-092 %s: result mass_kg vs CAD volume x per-part density "
                           "(volumes %r)" % (point, got[point]["mass_cad_volumes_mm3"]))

    def test_reaction_total_balances_applied_load(self):
        got = self.got()
        for point in POINTS:
            reaction = got[point]["reaction_force_N"]
            self.assertRel(reaction[0], APPLIED_N, TOL["reaction_rel"],
                           "%s reaction X on the fixed set" % point)
            self.assertLess(abs(reaction[1]) + abs(reaction[2]), 0.01 * APPLIED_N, reaction)

    def test_max_displacement_matches_pin(self):
        got = self.got()
        for point in POINTS:
            self.assertRel(got[point]["max_displacement_mm"],
                           PINS[point]["max_displacement_mm"],
                           TOL["max_displacement_rel"], "%s max displacement" % point)

    def test_max_von_mises_matches_pin(self):
        got = self.got()
        for point in POINTS:
            self.assertRel(got[point]["max_stress_mpa"], PINS[point]["max_stress_mpa"],
                           TOL["max_stress_rel"], "%s max von Mises" % point)

    def test_fixture_mesh_is_used(self):
        got = self.got()
        self.assertEqual(got["mesh"], PINS["mesh"])
        for point in POINTS:
            self.assertEqual(got[point]["mesh"]["mesh_order"], 1)
            self.assertGreater(got[point]["mesh"]["elements"], 0)

    # -- export artifacts ------------------------------------------------
    def test_results_csv_header_list_and_order(self):
        got = self.got()
        self.assertEqual(got["results_csv_header"], PINS["results_csv_header"])

    def test_pvd_entry_count_and_order(self):
        got = self.got()
        self.assertEqual(got["pvd_order"], PINS["pvd_order"])
        self.assertEqual(got["pvd_datasets"], PINS["pvd_datasets"])
        self.assertEqual(got["pvd_datasets"], len(got["pvd_order"]))

    def test_shared_vtu_scalar_ranges(self):
        got = self.got()
        for field, pin in PINS["scalar_range"].items():
            value = got["scalar_range"][field]
            for index in (0, 1):
                self.assertAlmostEqual(
                    value[index], pin[index],
                    delta=abs(pin[index]) * TOL["scalar_range_rel"] + TOL["scalar_range_abs"],
                    msg="%s range[%d]: %r vs pin %r" % (field, index, value, pin))
        # One range spans both models (the figures share it).
        self.assertAlmostEqual(got["scalar_range"]["displacement_magnitude"][1],
                               max(got[p]["max_displacement_mm"] for p in POINTS), places=9)

    def test_paraview_figures_share_the_range(self):
        self.got()
        from OptiFEM.core import paraview
        # Opt-in only: the isolated suite never discovers the real install.
        extra = os.environ.get("OPTIFEM_TEST_PARAVIEW_BIN") or None
        probe = paraview.probe(extra_bin=extra)
        if not probe.get("available"):
            self.skipTest("ParaView unavailable: %s" % str(probe.get("reason"))[:240])
        from runner.childcmd import python_child
        report_dir = self.tmp / "report"
        argv = python_child(ROOT / "run_study.py", "--report", "--export-dir",
                            str(self.export_dir), "--report-dir", str(report_dir),
                            "--report-backend", "html", "--paraview", "on",
                            *(["--paraview-bin", extra] if extra else []))
        proc = subprocess.run(argv, cwd=str(ROOT), capture_output=True, text=True,
                              timeout=1800)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        # Every figure is rendered with one shared range (render_meta_<model>.json),
        # and that range is the export's VTU scalar range.
        ranges = {}
        for label in ("baseline", "optimum"):
            meta = report_dir / "figures" / ("render_meta_%s.json" % label)
            self.assertTrue(meta.is_file(), meta)
            ranges[label] = json.loads(meta.read_text(encoding="utf-8")).get("ranges")
        self.assertTrue(ranges["baseline"], ranges)
        self.assertEqual(ranges["baseline"], ranges["optimum"])
        for field, pin in PINS["scalar_range"].items():
            for index in (0, 1):
                self.assertAlmostEqual(
                    ranges["baseline"][field][index], pin[index],
                    delta=abs(pin[index]) * TOL["scalar_range_rel"] + TOL["scalar_range_abs"],
                    msg="figure range %s[%d] %r vs pin %r" % (field, index,
                                                            ranges["baseline"][field], pin))


if __name__ == "__main__":
    unittest.main(verbosity=2)
