"""T-142: dependency-free HTML report backend and its fallback order."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import report


def model():
    return {
        "title": "OptiFEM optimization report",
        "sections": [
            {"heading": "Gate and counts",
             "paragraphs": ["Gate R2: 0.917226", "DOE runs: 24, verify runs: 1"],
             "table": {"headers": ["metric", "value"],
                       "rows": [["gate_r2", "0.917226"], ["doe_runs", "24"]]},
             "figures": []},
            {"heading": "Chosen design",
             "paragraphs": ["Tube_OD 14.502360", "mass_kg 0.015239007",
                            "margin_disp_mm 4.975305", "margin_stress_mpa 13.120978"],
             "figures": []},
            {"heading": "Pareto points",
             "table": {"headers": ["mass_kg", "max_stress_mpa"],
                       "rows": [["0.015239007", "16.879022"]]}, "figures": []},
            {"heading": "CSV and VTU files",
             "paragraphs": ["results.csv (25 rows, 29 columns)",
                            "vtu/baseline.vtu", "vtu/optimum.vtu"], "figures": []},
        ],
    }


class TestHtmlReport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t142-"))

    def test_html_is_self_contained_and_complete(self):
        png = self.tmp / "fig.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
        data = model()
        data["sections"][0]["figures"] = [{"path": str(png), "caption": "baseline"}]
        out = report.render_html(data, self.tmp / "report.html")
        text = out.read_text(encoding="utf-8")
        for needle in ("Gate R2: 0.917226", "Chosen design", "Pareto points",
                       "CSV and VTU files", "0.015239007", "14.502360",
                       "4.975305", "13.120978", "results.csv", "optimum.vtu",
                       "<table>", "data:image/png;base64,"):
            self.assertIn(needle, text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        self.assertNotIn("<link", text)
        self.assertNotIn("<script", text)

    def test_auto_falls_back_to_html_when_qt_and_latex_are_absent(self):
        with mock.patch.object(report, "load_report_data", return_value={}), \
                mock.patch.object(report, "make_figures",
                                  return_value={"figures": {}, "camera": {}}), \
                mock.patch.object(report, "build_report_model", return_value=model()), \
                mock.patch.object(report, "render_latex",
                                  side_effect=lambda m, p, t: Path(p).write_text("tex")), \
                mock.patch.object(report, "render_qt_pdf",
                                  side_effect=AssertionError("qt must not be tried")), \
                mock.patch.object(report.shutil, "which", return_value=None):
            manifest = report.build_report(self.tmp / "export", self.tmp / "report",
                                           "auto")
        self.assertEqual(manifest["backend_used"], "html")
        self.assertTrue((self.tmp / "report" / "report.html").is_file())
        self.assertIsNone(manifest["pages"])
        self.assertIn("no fixed page count", manifest["html"]["note"])

    def test_auto_uses_html_when_qt_import_raises(self):
        def boom(model_dict, path):
            raise ImportError("libQt5Qml.so.5: cannot open shared object file")
        with mock.patch.object(report, "load_report_data", return_value={}), \
                mock.patch.object(report, "make_figures",
                                  return_value={"figures": {}, "camera": {}}), \
                mock.patch.object(report, "build_report_model", return_value=model()), \
                mock.patch.object(report, "render_latex",
                                  side_effect=lambda m, p, t: Path(p).write_text("tex")), \
                mock.patch.object(report, "render_qt_pdf", side_effect=boom), \
                mock.patch.object(report.shutil, "which", return_value=None):
            manifest = report.build_report(self.tmp / "export", self.tmp / "report",
                                           "auto")
            forced = report.build_report(self.tmp / "export", self.tmp / "report2", "qt")
        self.assertEqual(manifest["backend_used"], "html")
        self.assertEqual(forced["backend_used"], "html")
        self.assertIn("libQt5Qml", forced["qt"]["error"])
        self.assertTrue((self.tmp / "report2" / "report.html").is_file())

    def test_forced_html_skips_latex_and_qt(self):
        with mock.patch.object(report, "load_report_data", return_value={}), \
                mock.patch.object(report, "make_figures",
                                  return_value={"figures": {}, "camera": {}}), \
                mock.patch.object(report, "build_report_model", return_value=model()), \
                mock.patch.object(report, "render_latex",
                                  side_effect=lambda m, p, t: Path(p).write_text("tex")), \
                mock.patch.object(report, "render_qt_pdf",
                                  side_effect=AssertionError("qt must not be tried")), \
                mock.patch.object(report.shutil, "which",
                                  return_value="/usr/bin/pdflatex"):
            manifest = report.build_report(self.tmp / "export", self.tmp / "report", "html")
        self.assertEqual(manifest["backend_used"], "html")
        self.assertIsNone(manifest["latex"])


if __name__ == "__main__":
    unittest.main()
