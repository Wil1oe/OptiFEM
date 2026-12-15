"""T-250 (G-119): the ParaView FOS figure annotates the per-part minimum FOS
(value, part, material), not the display clamp; the colour clamp stays and
is labelled as such. Hermetic: fake pvbatch, no ParaView."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import paraview, report  # noqa: E402
from tests.unit.test_paraview_figures import fake_pvbatch  # noqa: E402

FOS = {"min": {"fos": 7.54, "part": "Body001", "material": "Steel",
               "yield_mpa": 250.0, "peak_mpa": 33.2},
       "location": {"part": "Body001", "xyz": [1.0, 2.0, 3.0]}}


class TestAnnotation(unittest.TestCase):
    def test_per_part_minimum_not_the_clamp(self):
        note = paraview.fos_annotation(FOS)
        self.assertEqual(note["text"], "min FOS 7.54: Body001 (Steel)")
        self.assertEqual(note["value"], 7.54)
        self.assertEqual(note["location"], [1.0, 2.0, 3.0])

    def test_location_only_for_the_same_part(self):
        other = dict(FOS, location={"part": "Body", "xyz": [0, 0, 0]})
        self.assertIsNone(paraview.fos_annotation(other)["location"])

    def test_above_the_clamp_says_so(self):
        high = {"min": {"fos": 12.5, "part": "Plate", "material": "Al"}}
        self.assertIn("colour scale clamped at 10",
                      paraview.fos_annotation(high)["text"])
        self.assertIsNone(paraview.fos_annotation({"min": None}))
        self.assertIsNone(paraview.fos_annotation(None))

    def test_bar_title_names_the_clamp(self):
        self.assertEqual(paraview.fos_bar_title(),
                         "Factor of safety [-] (colour clamped at 10)")

    def test_render_script_uses_them(self):
        text = (ROOT / "Mod" / "OptiFEM" / "resources" / "paraview_render.py").read_text()
        self.assertIn('meta.get("fos_min")', text)
        self.assertIn('meta.get("fos_bar_title")', text)
        self.assertIn("(display clamp)", text)


class TestMetaFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t250-fos-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def test_render_models_gives_each_model_its_minimum(self):
        baseline, optimum = self.tmp / "baseline.vtu", self.tmp / "optimum.vtu"
        baseline.write_text("<VTKFile/>")
        optimum.write_text("<VTKFile/>")
        low = paraview.fos_annotation(FOS)
        result = paraview.render_models(
            {"baseline": baseline, "optimum": optimum}, self.tmp / "figures",
            meta={"yield_mpa": 45, "fos_min_by_model": {"optimum": low}},
            binary=fake_pvbatch(self.tmp))
        self.assertTrue(result["ok"], result)
        opt = json.loads((self.tmp / "figures" / "render_meta_optimum.json").read_text())
        base = json.loads((self.tmp / "figures" / "render_meta_baseline.json").read_text())
        self.assertEqual(opt["fos_min"]["text"], "min FOS 7.54: Body001 (Steel)")
        self.assertIsNone(base["fos_min"])
        self.assertIn("colour clamped", opt["fos_bar_title"])

    def test_report_passes_the_per_part_minimum(self):
        seen = {}

        def render_fn(vtu_paths, out_dir, meta=None, binary=None):
            seen["meta"] = meta
            return {"ok": True, "figures": {}, "models": {}, "missing": [],
                    "manifest": [], "note": None}
        report._paraview_figures(
            self.tmp, self.tmp / "report",
            {"vtu_manifest": {"entries": []}, "fos": {"optimum": FOS, "baseline": {}},
             "yields": {"parts": [{"part": "Body001", "material": "Steel",
                                   "yield_mpa": 250.0}]}},
            "auto", probe_fn=lambda: {"available": True, "binary": "/x",
                                      "reason": None, "probed": []},
            render_fn=render_fn)
        self.assertEqual(seen["meta"]["fos_min_by_model"]["optimum"]["part"], "Body001")
        self.assertNotIn("baseline", seen["meta"]["fos_min_by_model"])


if __name__ == "__main__":
    unittest.main()
