"""T-182: the standard isometric camera and its shared use."""

import importlib.util
import json
import math
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "Mod" / "OptiFEM" / "resources" / "paraview_render.py"

_NAMES = ("Calculator", "ColorBy", "GetActiveViewOrCreate",
          "GetColorTransferFunction", "GetScalarBar", "Hide", "OpenDataFile",
          "Render", "SaveScreenshot", "Show", "Sphere", "Text",
          "UpdatePipeline", "WarpByVector")
_simple = types.ModuleType("paraview.simple")
for _name in _NAMES:
    setattr(_simple, _name, lambda *args, **kwargs: None)
_paraview = types.ModuleType("paraview")
_paraview.simple = _simple
sys.modules["paraview"] = _paraview
sys.modules["paraview.simple"] = _simple
_spec = importlib.util.spec_from_file_location("t182_render", str(SCRIPT))
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)

BOUNDS = (0.0, 10.0, 0.0, 20.0, 0.0, 30.0)


class TestIsometricCamera(unittest.TestCase):
    def test_direction_is_the_normalised_diagonal(self):
        camera = render._isometric_camera(BOUNDS)
        vector = [camera["position"][i] - camera["focal_point"][i]
                  for i in range(3)]
        length = math.sqrt(sum(value * value for value in vector))
        for value in vector:
            self.assertAlmostEqual(value / length, 1.0 / math.sqrt(3.0), places=6)
        self.assertAlmostEqual(length / (0.5 * math.sqrt(1400.0)), 1.1, places=6)

    def test_parallel_projection_and_up_are_fixed(self):
        camera = render._isometric_camera(BOUNDS)
        self.assertTrue(camera["parallel_projection"])
        self.assertEqual(camera["view_up"], [0.0, 0.0, 1.0])

    def test_focal_point_and_scale_fit_the_bounds(self):
        camera = render._isometric_camera(BOUNDS)
        self.assertEqual(camera["focal_point"], [5.0, 10.0, 15.0])
        radius = 0.5 * math.sqrt(1400.0)
        self.assertAlmostEqual(camera["parallel_scale"], radius * 1.1, places=6)
        low, high = camera["clipping_range"]
        self.assertGreater(low, 0.0)
        self.assertGreater(high, low)

    def test_explicit_camera_wins(self):
        supplied = {"position": [1.0, 2.0, 3.0], "parallel_scale": 7.0}
        self.assertIs(render._choose_camera(supplied, BOUNDS), supplied)
        self.assertNotEqual(render._choose_camera(None, BOUNDS)["position"],
                            supplied["position"])

    def test_figures_stay_1200_by_800(self):
        self.assertEqual((render.WIDTH, render.HEIGHT), (1200, 800))

    def test_both_models_get_the_same_camera(self):
        sys.path.insert(0, str(ROOT))
        from OptiFEM.core import paraview
        from tests.unit.test_paraview_figures import fake_pvbatch
        tmp = Path(tempfile.mkdtemp(prefix="t182-"))
        baseline = tmp / "baseline.vtu"
        optimum = tmp / "optimum.vtu"
        baseline.write_text("<VTKFile/>")
        optimum.write_text("<VTKFile/>")
        binary = fake_pvbatch(tmp)
        result = paraview.render_models(
            {"baseline": baseline, "optimum": optimum}, tmp / "figures",
            meta={"yield_mpa": 45}, binary=binary)
        self.assertTrue(result["ok"], result)
        baseline_meta = json.loads((tmp / "figures" / "render_meta_baseline.json").read_text())
        optimum_meta = json.loads((tmp / "figures" / "render_meta_optimum.json").read_text())
        self.assertIsNone(baseline_meta["camera"])
        self.assertEqual(optimum_meta["camera"], result["camera"])

    def test_no_yield_has_no_pipeline_errors(self):
        sys.path.insert(0, str(ROOT))
        from OptiFEM.core import paraview
        from tests.unit.test_paraview_figures import fake_pvbatch
        tmp = Path(tempfile.mkdtemp(prefix="t182-fos-"))
        baseline = tmp / "baseline.vtu"
        baseline.write_text("<VTKFile/>")
        binary = fake_pvbatch(tmp)
        result = paraview.render_models({"baseline": baseline}, tmp / "figures",
                                        meta={}, binary=binary)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["skipped"]), 1)
        text = json.dumps(result)
        self.assertNotIn("vtkSMParaViewPipelineController", text)
        self.assertNotIn("Invalid producer", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
