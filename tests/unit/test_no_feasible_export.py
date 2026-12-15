"""T-250 (G-127): export and report work when the study has no feasible
optimum: the baseline plus the closest design (smallest worst utilisation),
labelled as such; the report says 'no feasible design' and lists the
closest designs with governing part and margin. With a feasible optimum
nothing changes. Hermetic: export steps faked, no FreeCAD."""

import contextlib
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

from OptiFEM.core import report  # noqa: E402
from tests.unit.test_export_paths import make_study, run_study_module  # noqa: E402

CONSTRAINTS = {"max_displacement_mm": 50.0, "max_stress_mpa": None,
               "stress_limit": {"kind": "per_part_fos", "fos": 2.0}}


def row(od, util, disp, part="Bamboo_Long", mass=5.0):
    return {"values": {"OD": od}, "mass_kg": mass, "max_stress_mpa": 40.0,
            "max_displacement_mm": disp, "feasible": False, "stress_utilisation": util,
            "governing_part": part, "stress_mpa": 22.5 * util, "stress_limit_mpa": 22.5}


def infeasible_optimization():
    return {"status": "no_feasible_design", "selection_mode": "direct",
            "feasible_count": 0, "chosen": None, "constraints": CONSTRAINTS,
            "closest": [row(80, 1.20, 30.0), row(85, 1.05, 32.0)],
            "candidates_scored": [row(80, 1.20, 30.0), row(85, 1.05, 32.0),
                                  row(70, 0.90, 61.0), row(90, 1.4, 20.0, "Plate_Left")]}


class TestClosest(unittest.TestCase):
    def test_order_governing_and_margin(self):
        m = run_study_module()
        rows = m.closest_designs(infeasible_optimization())
        self.assertEqual([r["values"]["OD"] for r in rows], [85, 80, 70])
        self.assertAlmostEqual(rows[0]["worst_utilisation"], 1.05)
        self.assertEqual(rows[0]["governing"], "Bamboo_Long")
        self.assertAlmostEqual(rows[0]["margin"], -0.05)
        self.assertEqual(rows[2]["governing"], "displacement")   # 61/50
        self.assertAlmostEqual(rows[2]["worst_utilisation"], 1.22)
        self.assertFalse(rows[0]["feasible"])
        self.assertAlmostEqual(rows[0]["margin_disp_mm"], 18.0)
        self.assertEqual(m.closest_designs({"status": "no_feasible_design"}), [])


class TestExport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t250-nofeas-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def export(self, optimization):
        study = self.tmp / "study.json"
        study.write_text("{}")
        source = self.tmp / "model.FCStd"
        source.write_bytes(b"model")
        workdir = self.tmp / "run"
        workdir.mkdir(exist_ok=True)
        (workdir / "optimization.json").write_text(json.dumps(optimization))
        export_dir = workdir / "export"
        m = run_study_module()
        seen = {}

        def fake_csv(_study, _workdir, out, _materials=None):
            path = out / "results.csv"
            path.write_text("a\n1\n")
            (out / "results.schema.json").write_text("{}")
            return path, [{}], {"columns": ["a"]}

        def fake_vtu(_study, _workdir, out, chosen, _pareto):
            seen["vtu"] = chosen
            path = out / "optimum.pvd"
            path.write_text("<pvd/>")
            manifest = {"entries": [], "order": ["baseline", "optimum"],
                        "scalar_range": {}, "optimum": {"hash": "x"}}
            (out / "vtu_manifest.json").write_text(json.dumps(manifest))
            return path, manifest

        def fake_model(_study, _path, _workdir, out, chosen):
            seen["model"] = chosen
            path = out / "model_optimum.FCStd"
            path.write_bytes(b"copy")
            sidecar = {"values": chosen["values"]}
            (out / "optimum.json").write_text(json.dumps(sidecar))
            return path, sidecar

        err = io.StringIO()
        with mock.patch.object(m, "_study_load", return_value={}), \
                mock.patch.object(m, "_base_document", return_value=source), \
                mock.patch.object(m, "_export_csv", side_effect=fake_csv), \
                mock.patch.object(m, "_export_vtu_collection", side_effect=fake_vtu), \
                mock.patch.object(m, "_export_model_optimum", side_effect=fake_model), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = m.export_study(study, workdir, export_dir)
        return code, export_dir, seen, err.getvalue()

    def test_no_feasible_exports_the_closest_design_labelled(self):
        code, export_dir, seen, err = self.export(infeasible_optimization())
        self.assertEqual(code, 0)
        self.assertEqual(seen["vtu"]["values"], {"OD": 85})
        self.assertEqual(seen["model"]["values"], {"OD": 85})
        manifest = json.loads((export_dir / "export_manifest.json").read_text())
        self.assertEqual(manifest["selection"]["kind"], "closest")
        self.assertFalse(manifest["selection"]["feasible"])
        self.assertEqual(len(manifest["selection"]["closest"]), 3)
        optimum = json.loads((export_dir / "optimum.json").read_text())
        self.assertEqual(optimum["label"], "closest design (not feasible)")
        vtu = json.loads((export_dir / "vtu_manifest.json").read_text())
        self.assertEqual(vtu["optimum"]["kind"], "closest")
        self.assertIn("no feasible design", err)

    def test_feasible_optimum_is_unchanged(self):
        code, export_dir, seen, _err = self.export(
            {"status": "passed", "chosen": {"values": {"OD": 75}}})
        self.assertEqual(code, 0)
        manifest = json.loads((export_dir / "export_manifest.json").read_text())
        self.assertNotIn("selection", manifest)
        self.assertNotIn("kind", json.loads((export_dir / "optimum.json").read_text()))

    def test_no_closest_rows_still_refuses(self):
        m = run_study_module()
        workdir = self.tmp / "empty"
        workdir.mkdir()
        (workdir / "optimization.json").write_text(json.dumps(
            {"status": "no_feasible_design", "chosen": None}))
        with self.assertRaises(m.ExportError):
            m.export_study(self.tmp / "study.json", workdir)


class TestReport(unittest.TestCase):
    def test_report_states_no_feasible_and_lists_closest(self):
        tmp = Path(tempfile.mkdtemp(prefix="t250-report-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        _study, workdir, export_dir = make_study(tmp / "A")
        optimization = infeasible_optimization()
        (workdir / "optimization.json").write_text(json.dumps(optimization))
        m = run_study_module()
        closest = m.closest_designs(optimization)
        manifest = json.loads((export_dir / "export_manifest.json").read_text())
        manifest["selection"] = {"kind": "closest", "feasible": False,
                                 "label": "closest design (not feasible)",
                                 "chosen": closest[0], "closest": closest}
        (export_dir / "export_manifest.json").write_text(json.dumps(manifest))
        with contextlib.redirect_stdout(io.StringIO()):
            data = report.load_report_data(export_dir)
        self.assertEqual(data["optimization"]["chosen"]["values"], {"OD": 85})
        model = report.build_report_model(
            dict(data, vtu_manifest={"order": [], "scalar_range": {
                "displacement_magnitude": [0, 1], "von_mises_stress": [0, 1]}}), [])
        headings = [section["heading"] for section in model["sections"]]
        self.assertEqual(headings[1], report.NO_FEASIBLE_HEADING)
        self.assertIn(report.CLOSEST_HEADING, headings)
        self.assertNotIn("Chosen optimum", headings)
        section = model["sections"][1]
        self.assertIn("No feasible design", section["paragraphs"][0])
        self.assertEqual([r[3] for r in section["table"]["rows"]],
                         ["Bamboo_Long", "Bamboo_Long", "displacement"])
        self.assertEqual(section["table"]["rows"][0][5], "-5.0%")

    def test_feasible_report_has_no_such_section(self):
        tmp = Path(tempfile.mkdtemp(prefix="t250-report-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        _study, _workdir, export_dir = make_study(tmp / "A")
        with contextlib.redirect_stdout(io.StringIO()):
            data = report.load_report_data(export_dir)
        model = report.build_report_model(
            dict(data, vtu_manifest={"order": [], "scalar_range": {
                "displacement_magnitude": [0, 1], "von_mises_stress": [0, 1]}}), [])
        headings = [section["heading"] for section in model["sections"]]
        self.assertNotIn(report.NO_FEASIBLE_HEADING, headings)


if __name__ == "__main__":
    unittest.main()
