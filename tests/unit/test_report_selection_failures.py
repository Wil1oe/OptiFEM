"""T-210: report failure taxonomy from CSV statuses and the selection section."""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import report

DIRECT_LINE = ("Direct selection: lightest measured feasible DOE row, verified on the "
               "finer mesh; no surrogate, no R² gate.")


def _row(status, code="", feasible="False"):
    return {"status": status, "failure_code": code, "feasible": feasible}


def data(rows, mode="direct"):
    optimization = {
        "selection_mode": mode,
        "constraints": {"max_displacement_mm": 3.75, "max_stress_mpa": 22.5},
        "doe": {"n": 96, "seed": 0, "sample_hash": "abc"},
        "fea": {"doe_runs": 96, "infill": [], "verify_runs": 1},
        "chosen": {"values": {"Bamboo_OD": 53.31, "Bamboo_Wall_Thickness": 5.18},
                   "mass_kg": 0.1014, "max_stress_mpa": 15.27,
                   "max_displacement_mm": 0.227, "feasible": True,
                   "margin_disp_mm": 3.523, "margin_stress_mpa": 7.23}}
    if mode != "direct":
        optimization["gate_r2"] = 0.91
        optimization["holdout"] = {"mass": {"r2": 0.99, "cv_r2": 0.98}}
    return {"study": {"name": "s", "parameters": []}, "manifest": {},
            "optimization": optimization, "rows": rows, "schema": {"columns": []},
            "vtu_manifest": {"order": [], "scalar_range": {
                "displacement_magnitude": [0, 1], "von_mises_stress": [0, 1]}},
            "optimum": {}, "geometry": {}}


def text_of(model):
    lines = []
    for section in model["sections"]:
        lines.append(section["heading"])
        lines.extend(section.get("paragraphs") or [])
        for row in (section.get("table") or {}).get("rows") or []:
            lines.append(" ".join(str(cell) for cell in row))
    return "\n".join(lines)


ROWS_WITH_FAILURES = ([_row("done", feasible="True")] * 3 + [_row("done")] * 2
                      + [_row("failed", "M001")] * 3 + [_row("failed", "S002")] * 2)


class TestFailureTaxonomy(unittest.TestCase):
    def test_failures_counted_per_code(self):
        text = text_of(report.build_report_model(data(ROWS_WITH_FAILURES), {}))
        self.assertNotIn("no failed attempts", text)
        self.assertIn("5/10 attempts failed", text)
        self.assertIn("M001 (MeshError): 3", text)
        self.assertIn("S002", text)
        self.assertIn(": 2", text)
        self.assertNotIn("all successful", text)

    def test_no_failures(self):
        rows = [_row("done", feasible="True")] * 4
        text = text_of(report.build_report_model(data(rows), {}))
        self.assertIn("no failed attempts", text)
        self.assertIn("0/4 attempts failed", text)


class TestSelectionSection(unittest.TestCase):
    def test_direct_mode(self):
        model = report.build_report_model(data(ROWS_WITH_FAILURES), {})
        headings = [s["heading"] for s in model["sections"]]
        self.assertIn("Selection", headings)
        text = text_of(model)
        self.assertIn("Selection mode: direct", text)
        self.assertIn(DIRECT_LINE, text)
        self.assertIn("Bamboo_OD=53.31", text)
        self.assertNotIn("Gate R2", text)
        # margins against the study limits, not placeholder constants
        self.assertIn("3.75 mm", text)
        self.assertIn("22.5 MPa", text)
        self.assertNotIn("4.0e-5 mm", text)
        self.assertNotIn("1.0 MPa", text)

    def test_surrogate_mode_keeps_gate_lines(self):
        text = text_of(report.build_report_model(data(ROWS_WITH_FAILURES, "surrogate"), {}))
        self.assertIn("Selection mode: surrogate", text)
        self.assertIn("Gate R2 (minimum holdout): 0.91", text)
        self.assertIn("Holdout R2 mass", text)
        self.assertNotIn("no surrogate", text)

    def test_latex_and_html_backends_carry_selection(self):
        tmp = Path(tempfile.mkdtemp(prefix="t210-report-"))
        model = report.build_report_model(data(ROWS_WITH_FAILURES), {})
        html = report.render_html(model, tmp / "report.html").read_text(encoding="utf-8")
        self.assertIn("Direct selection: lightest measured feasible DOE row", html)
        self.assertIn("5/10 attempts failed", html)
        template = ROOT / "Mod" / "OptiFEM" / "resources" / "report_template.tex"
        tex = report.render_latex(model, tmp / "report.tex", template).read_text(encoding="utf-8")
        self.assertIn("Direct selection: lightest measured feasible DOE row", tex)
        self.assertIn(r"no R\textsuperscript{2} gate", tex)
        self.assertNotIn("²", tex)


if __name__ == "__main__":
    unittest.main(verbosity=2)
