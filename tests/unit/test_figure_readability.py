"""T-244 (G-134): readable result figures on large meshes.

ParaView render script helpers (against a stub paraview.simple): no mesh
edges above EDGE_CELL_LIMIT cells, one colour bar per figure, a camera that
frames the whole part with its long axis across the image; and the
matplotlib fallback's projection plane (largest extent, never end-on)."""

import importlib.util
import math
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
SCRIPT = ROOT / "Mod" / "OptiFEM" / "resources" / "paraview_render.py"


def _load_render():
    simple = types.ModuleType("paraview.simple")
    for name in ("Calculator", "ColorBy", "GetActiveViewOrCreate",
                 "GetColorTransferFunction", "GetScalarBar", "Hide", "OpenDataFile",
                 "Render", "SaveScreenshot", "Show", "Sphere", "Text",
                 "UpdatePipeline", "WarpByVector"):
        setattr(simple, name, lambda *args, **kwargs: None)
    pv = types.ModuleType("paraview")
    pv.simple = simple
    saved = {name: sys.modules.get(name) for name in ("paraview", "paraview.simple")}
    sys.modules.update({"paraview": pv, "paraview.simple": simple})
    try:
        spec = importlib.util.spec_from_file_location("t244_render", str(SCRIPT))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value
    return module


render = _load_render()
# The bent joint at defaults: x 110 mm, y -200..1290, z -45..560.
BENT = (-55.0, 55.0, -200.0, 1290.0, -45.0, 560.0)


def _screen(camera):
    position, focal = camera["position"], camera["focal_point"]
    direction = render._unit([position[i] - focal[i] for i in range(3)])
    up = render._unit(camera["view_up"])
    right = render._unit(render._cross([-v for v in direction], up))
    return direction, up, right


class TestRepresentation(unittest.TestCase):
    def test_edges_only_on_small_meshes(self):
        self.assertEqual(render.EDGE_CELL_LIMIT, 20000)
        self.assertEqual(render.surface_representation(5000), "Surface With Edges")
        self.assertEqual(render.surface_representation(20000), "Surface With Edges")
        self.assertEqual(render.surface_representation(20001), "Surface")
        self.assertEqual(render.surface_representation(230000), "Surface")
        self.assertEqual(render.surface_representation(None), "Surface")

    def test_no_hard_coded_edges_in_the_render_loop(self):
        text = SCRIPT.read_text()
        self.assertNotIn('SetRepresentationType("Surface With Edges")', text)
        self.assertIn("SetRepresentationType(representation)", text)


class TestOneColourBar(unittest.TestCase):
    def test_only_the_shown_field_keeps_its_bar(self):
        bars = {name: types.SimpleNamespace(Visibility=1)
                for name in ("displacement_magnitude", "von_mises_stress", "fos")}
        visible = render._show_only_bar(None, bars, "von_mises_stress")
        self.assertEqual(visible, ["von_mises_stress"])
        self.assertEqual([bar.Visibility for bar in bars.values()], [0, 1, 0])

    def test_missing_bar_is_ignored(self):
        bars = {"a": None, "b": types.SimpleNamespace(Visibility=1)}
        self.assertEqual(render._show_only_bar(None, bars, "a"), [])
        self.assertEqual(bars["b"].Visibility, 0)


class TestFramedCamera(unittest.TestCase):
    def corners(self, bounds):
        return [(x, y, z) for x in bounds[0:2] for y in bounds[2:4] for z in bounds[4:6]]

    def test_long_axis_runs_across_the_image(self):
        camera = render._framed_camera(BENT)
        direction, up, right = _screen(camera)
        self.assertEqual(camera["long_axis"], "y")
        self.assertGreater(abs(right[1]), 0.85)        # y runs left-right
        self.assertGreater(up[2], 0.8)                 # z stays up
        self.assertGreater(abs(direction[0]), 0.8)     # looking mostly along x
        self.assertGreater(abs(direction[1]), 0.1)     # not a flat side view
        self.assertTrue(camera["parallel_projection"])

    def test_every_corner_is_inside_the_image(self):
        for bounds in (BENT, (0, 10, 0, 20, 0, 30), (0, 500, 0, 40, 0, 40),
                       (0, 30, 0, 30, 0, 900)):
            camera = render._framed_camera(bounds)
            _direction, up, right = _screen(camera)
            focal = camera["focal_point"]
            half_h = camera["parallel_scale"]
            half_w = half_h * render.WIDTH / render.HEIGHT
            bar_edge = half_w * (1.0 - 2.0 * render.BAR_FRACTION)
            for corner in self.corners(bounds):
                offset = [corner[i] - focal[i] for i in range(3)]
                self.assertLessEqual(abs(render._dot(offset, up)), half_h * 1.0001)
                x = render._dot(offset, right)
                self.assertGreaterEqual(x, -half_w * 1.0001)
                self.assertLessEqual(x, bar_edge * 1.0001)   # left of the colour bar

    def test_the_part_fills_the_image(self):
        camera = render._framed_camera(BENT)
        # the old isometric view used half the bounding-box diagonal x 1.1
        diagonal = math.sqrt(110.0 ** 2 + 1490.0 ** 2 + 605.0 ** 2)
        self.assertLess(camera["parallel_scale"], 0.5 * diagonal * 1.1 * 0.8)

    def test_vertical_long_part_is_laid_across(self):
        camera = render._framed_camera((0, 30, 0, 30, 0, 900))
        _direction, up, right = _screen(camera)
        self.assertEqual(camera["long_axis"], "z")
        self.assertGreater(abs(right[2]), 0.85)

    def test_default_camera_is_the_framed_one_and_explicit_wins(self):
        self.assertEqual(render._choose_camera(None, BENT)["mode"], "framed_long_axis")
        supplied = {"position": [1.0, 2.0, 3.0]}
        self.assertIs(render._choose_camera(supplied, BENT), supplied)

    def test_union_bounds_covers_the_warped_shape(self):
        self.assertEqual(render._union_bounds([0, 1, 0, 1, 0, 1], [0.5, 2, -1, 0.5, 0, 3]),
                         [0, 2, -1, 1, 0, 3])
        self.assertIsNone(render._union_bounds(None))


class TestFallbackProjection(unittest.TestCase):
    def setUp(self):
        from OptiFEM.core import report
        self.plane = report.projection_plane

    def test_bent_joint_is_drawn_side_on(self):
        points = [(x, y, z) for x in BENT[0:2] for y in BENT[2:4] for z in BENT[4:6]]
        plane = self.plane(points)
        self.assertEqual(plane["name"], "Y-Z")
        self.assertEqual(plane["view"], 0)

    def test_flat_plate_is_drawn_from_above(self):
        points = [(x, y, z) for x in (0, 400) for y in (0, 300) for z in (0, 5)]
        self.assertEqual(self.plane(points)["name"], "X-Y")

    def test_upright_tube_keeps_the_classic_x_z_view(self):
        points = [(x, y, z) for x in (-10, 10) for y in (-10, 10) for z in (0, 200)]
        plane = self.plane(points)
        self.assertEqual(plane["name"], "X-Z")
        self.assertEqual(plane["vertical"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
