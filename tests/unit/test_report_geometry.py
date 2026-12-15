"""T-199: the report shows geometry warnings, never raw console lines."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import report  # noqa: E402


def data_with(geometry):
    return {
        "study": {"name": "ring", "schema": "optifem/study/v1",
                  "base_document": "model.FCStd", "parameters": []},
        "manifest": {"workdir": "/tmp/run"},
        "optimization": {},
        "rows": [],
        "schema": {"columns": []},
        "vtu_manifest": {"order": [],
                         "scalar_range": {
                             "displacement_magnitude": [0.0, 1.0],
                             "von_mises_stress": [0.0, 1.0]}},
        "optimum": {"source_sha256": "a", "copy_sha256": "b"},
        "geometry": geometry,
    }


RAW = "TopoShapeExpansion.cpp(4847): makeElementFace: resulting face is invalid"


class GeometrySection(unittest.TestCase):
    def test_invalid_model_shows_section_and_count(self):
        model = report.build_report_model(
            data_with({"valid": False,
                       "warnings": [{"object": "Sketch.1", "message": RAW}]}),
            [])
        section = next(s for s in model["sections"]
                       if s["heading"] == "Geometry warnings")
        self.assertIn("model geometry invalid: 1 warning(s)",
                      section["paragraphs"])
        self.assertEqual(section["table"]["rows"],
                         [["Sketch.1",
                           "makeElementFace: resulting face is invalid"]])

    def test_clean_geometry_has_no_section(self):
        model = report.build_report_model(
            data_with({"valid": True, "warnings": []}), [])
        headings = [s["heading"] for s in model["sections"]]
        self.assertNotIn("Geometry warnings", headings)

    def test_no_geometry_key_is_unchanged(self):
        data = data_with({})
        data.pop("geometry")
        model = report.build_report_model(data, [])
        headings = [s["heading"] for s in model["sections"]]
        self.assertNotIn("Geometry warnings", headings)

    def test_raw_console_never_reaches_the_rendered_body(self):
        model = report.build_report_model(
            data_with({"valid": False,
                       "warnings": [{"object": "Sketch.1", "message": RAW}],
                       "console": [RAW]}),
            [])
        body = "\n".join(report._render_section_latex(section)
                         for section in model["sections"])
        self.assertNotIn("TopoShapeExpansion", body)
        self.assertIn("makeElementFace", body)
        html = report.render_html(model, Path("/tmp/t199-report.html"))
        text = Path(html).read_text(encoding="utf-8") if hasattr(html, "read_text") \
            else ""
        self.assertNotIn("TopoShapeExpansion", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
