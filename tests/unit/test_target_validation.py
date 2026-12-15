"""T-098: target type validation, null bindings, failure format, dark mode."""

import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, parameters, runner, targets  # noqa: E402


class Vec:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


class FakePlane:
    TypeId = "Part::GeomPlane"


class FakeCylinder:
    TypeId = "Part::GeomCylinder"

    def __init__(self, radius=5.0, center=(0.0, 0.0, 0.0), axis=(0.0, 0.0, 1.0)):
        self.Radius = radius
        self.Center = Vec(*center)
        self.Axis = Vec(*axis)


class FakeCone:
    TypeId = "Part::GeomCone"

    def __init__(self, radius1=5.0, radius2=2.0, height=10.0,
                 center=(0.0, 0.0, 0.0), axis=(0.0, 0.0, 1.0)):
        self.Radius1 = radius1
        self.Radius2 = radius2
        self.Height = height
        self.Center = Vec(*center)
        self.Axis = Vec(*axis)


class FakeTorus:
    TypeId = "Part::GeomTorus"


class FakeFace:
    ShapeType = "Face"
    Surface = FakePlane()
    CenterOfMass = Vec(0.0, 0.0, 10.0)

    def normalAt(self, u, v=0):
        if v is None:
            raise TypeError("function takes exactly 1 argument (2 given)")
        return Vec(0.0, 0.0, 1.0)


class FakeCurvedFace(FakeFace):
    Surface = FakeCylinder()

    def __init__(self, surface=None, box=None):
        if surface is not None:
            self.Surface = surface
        if box is not None:
            self.BoundBox = box


class FakeEdge:
    ShapeType = "Edge"

    def normalAt(self, *args):
        raise TypeError("function takes exactly 1 argument (2 given)")


class FakeVertex:
    ShapeType = "Vertex"


class FakeShape:
    def __init__(self, elements):
        self.elements = elements

    def getElement(self, sub):
        return self.elements[sub]


class FakeDoc:
    def __init__(self, shape):
        self.Shape = shape

    def getObject(self, name):
        return types.SimpleNamespace(Shape=self.Shape)


def mesh():
    m = deck.Mesh(nodes={}, elements={})
    for index in range(4):
        m.nodes[index + 1] = deck.Node(index + 1, float(index), 0.0, 10.0)
    m.node_sets["Body"] = {1, 2, 3, 4}
    return m


def doc_for(**elements):
    return FakeDoc(FakeShape(elements))


class TestTargetType(unittest.TestCase):
    def test_edge_is_rejected_with_its_own_message(self):
        doc = doc_for(Edge1=FakeEdge())
        with self.assertRaises(targets.TargetError) as caught:
            targets.resolve_target(mesh(), {"kind": "face", "part": "Body",
                                            "sub": "Edge1"}, doc)
        text = str(caught.exception)
        self.assertIn("TGT_TYPE", text)
        self.assertIn("Body.Edge1", text)
        self.assertIn("is an edge; select a face", text)
        self.assertNotIn("not planar", text)

    def test_vertex_is_rejected(self):
        doc = doc_for(Vertex3=FakeVertex())
        with self.assertRaises(targets.TargetError) as caught:
            targets.resolve_target(mesh(), {"kind": "face", "part": "Body",
                                            "sub": "Vertex3"}, doc)
        self.assertIn("is a vertex; select a face", str(caught.exception))

    def test_planar_face_resolves(self):
        doc = doc_for(Face6=FakeFace())
        info = targets.resolve_target(mesh(), {"kind": "face", "part": "Body",
                                               "sub": "Face6"}, doc)
        self.assertEqual(info["count"], 4)
        self.assertEqual(info["detail"]["axis"], "z")
        self.assertAlmostEqual(info["detail"]["value"], 10.0)

    def test_unsupported_surface_lists_the_supported_set(self):
        doc = doc_for(Face2=FakeCurvedFace(FakeTorus()))
        with self.assertRaises(targets.TargetError) as caught:
            targets.resolve_target(mesh(), {"kind": "face", "part": "Body",
                                            "sub": "Face2"}, doc)
        text = str(caught.exception)
        self.assertIn("TGT_NONPLANAR", text)
        self.assertIn("torus", text)
        self.assertIn("supported surfaces: plane, cylinder, cone", text)

    def test_cylinder_face_resolves_nodes(self):
        solid = deck.Mesh(nodes={}, elements={})
        for index, (x, y, z) in enumerate([(5, 0, 0), (0, 5, 0), (-5, 0, 5), (0, -5, 10),
                                           (0, 0, 0), (5, 0, 10)]):
            solid.nodes[index + 1] = deck.Node(index + 1, float(x), float(y), float(z))
        solid.node_sets["Body"] = set(solid.nodes)
        doc = doc_for(Face1=FakeCurvedFace(FakeCylinder(radius=5.0)))
        info = targets.resolve_target(solid, {"kind": "face", "part": "Body",
                                             "sub": "Face1"}, doc)
        self.assertEqual(info["count"], 5, "nodes at r=5, axial extent unknown")
        self.assertEqual(info["detail"]["surface"], "Cylinder")
        self.assertAlmostEqual(info["detail"]["radius"], 5.0)
        self.assertTrue(info["node_set"].startswith("TGT_"))

    def test_cone_face_resolves_nodes(self):
        solid = deck.Mesh(nodes={}, elements={})
        # Radius shrinks from 5 at z=0 to 2 at z=10: r(z) = 5 - 0.3 z.
        for index, (x, y, z) in enumerate([(5, 0, 0), (3.5, 0, 5), (2, 0, 10), (0, 0, 0)]):
            solid.nodes[index + 1] = deck.Node(index + 1, float(x), float(y), float(z))
        solid.node_sets["Body"] = set(solid.nodes)
        doc = doc_for(Face1=FakeCurvedFace(FakeCone(radius1=5.0, radius2=2.0, height=10.0)))
        info = targets.resolve_target(solid, {"kind": "face", "part": "Body",
                                             "sub": "Face1"}, doc)
        self.assertEqual(info["count"], 3)
        self.assertEqual(info["detail"]["surface"], "Cone")

    def test_cylinder_target_is_deterministic(self):
        solid = deck.Mesh(nodes={}, elements={})
        for index, (x, y, z) in enumerate([(5, 0, 0), (0, 5, 0), (0, 0, 0)]):
            solid.nodes[index + 1] = deck.Node(index + 1, float(x), float(y), float(z))
        solid.node_sets["Body"] = set(solid.nodes)
        doc = doc_for(Face1=FakeCurvedFace(FakeCylinder()))
        first = targets.resolve_target(solid, {"kind": "face", "part": "Body",
                                               "sub": "Face1"}, doc)
        second = targets.resolve_target(solid, {"kind": "face", "part": "Body",
                                                "sub": "Face1"}, doc)
        self.assertEqual(first["count"], 2)
        self.assertEqual(first["node_set"], second["node_set"])


class TestCurvedLoads(unittest.TestCase):
    def mesh(self):
        solid = deck.Mesh(nodes={}, elements={})
        for index in range(4):
            angle = index * 1.5707963
            solid.nodes[index + 1] = deck.Node(index + 1, 5.0 * __import__("math").cos(angle),
                                               5.0 * __import__("math").sin(angle), 0.0)
        solid.elements[1] = deck.Element(1, "C3D8", (1, 2, 3, 4, 1, 2, 3, 4))
        solid.node_sets["BOSS"] = {1, 2, 3, 4}
        return solid

    def deck_text(self, loads, boundaries):
        return deck.build({"title": "t",
                           "materials": {"Steel": {"E": 210000, "nu": 0.3, "density": 7.85e-9}},
                           "steps": [{"loads": loads, "boundaries": boundaries}],
                           "pretensions": [], "surfaces": [], "beam_bolt": None},
                          mesh=self.mesh())

    def test_total_force_is_split_without_duplicates(self):
        text = self.deck_text([{"node_set": "BOSS", "dof": 1, "magnitude": 100.0,
                                "total": True}],
                              [{"node_set": "BOSS", "dof": [1, 2, 3], "value": 0.0}])
        cload = text.split("*CLOAD", 1)[1].split("*", 1)[0]
        rows = [row for row in cload.splitlines() if row.strip()]
        self.assertEqual(len(rows), 4)
        node_ids = [row.split(",")[0].strip() for row in rows]
        self.assertEqual(node_ids, ["1", "2", "3", "4"], "one row per node")
        for row in rows:
            self.assertIn("25", row)
        boundary = text.split("*BOUNDARY", 1)[1].split("*", 1)[0]
        fixed = [row for row in boundary.splitlines() if row.strip()]
        self.assertEqual(len(fixed), 12, "4 nodes x 3 DOFs")

    def test_normalat_arity_is_never_masked(self):
        # FakeFace.normalAt raises the exact operator TypeError for a 2-arg call.
        face = FakeFace()
        face.normalAt = lambda *args: (_ for _ in ()).throw(
            TypeError("function takes exactly 1 argument (2 given)"))
        doc = doc_for(Face1=face)
        with self.assertRaises(targets.TargetError) as caught:
            targets.resolve_target(mesh(), {"kind": "face", "part": "Body",
                                            "sub": "Face1"}, doc)
        text = str(caught.exception)
        self.assertIn("TGT_NORMAL", text)
        self.assertIn("cannot compute the normal", text)
        self.assertNotIn("not planar", text)


class TestNullBinding(unittest.TestCase):
    def study(self):
        return {
            # study_to_job resolves materials first (P012), so the fixture needs
            # a usable material even though these tests only inspect bindings.
            "material": {"name": "Steel", "density": 7850.0, "E": 210000.0,
                         "nu": 0.3, "yield": 250.0},
            "parameters": [
                {"id": "Length", "type": "continuous", "min": 10, "max": 20,
                 "binding": {"kind": "property", "object": "Body", "property": "Length"}},
                {"id": "OD", "type": "continuous", "min": 20, "max": 30,
                 "binding": {"kind": "constraint", "sketch": "Sketch", "constraint_index": 0}},
                {"id": "Wall", "type": "continuous", "min": 1, "max": 3,
                 "binding": {"kind": "constraint", "sketch": "Sketch", "constraint_index": 1}},
            ]}

    def test_null_value_is_held_not_sent(self):
        job = runner.study_to_job(self.study(),
                                  {"Length": None, "OD": 25.0, "Wall": 2.0},
                                  "model.FCStd", Path("/tmp/run"))
        names = [item["binding"]["name"] for item in job["parameters"]]
        self.assertEqual(sorted(names), ["OD", "Wall"])
        self.assertEqual(job["held_parameters"], ["Length"])
        for item in job["parameters"]:
            self.assertIsNotNone(item["value"])

    def test_operator_shape_keeps_two_constraint_bindings(self):
        job = runner.study_to_job(self.study(),
                                  {"Length": None, "OD": 25.0, "Wall": 2.0},
                                  "model.FCStd", Path("/tmp/run"))
        kinds = sorted(item["binding"]["kind"] for item in job["parameters"])
        self.assertEqual(kinds, ["constraint", "constraint"])

    def test_sampled_value_survives(self):
        job = runner.study_to_job(self.study(),
                                  {"Length": 15.0, "OD": 25.0, "Wall": 2.0},
                                  "model.FCStd", Path("/tmp/run"))
        values = {item["binding"]["name"]: item["value"] for item in job["parameters"]}
        self.assertEqual(values["Length"], 15.0)
        self.assertEqual(job["held_parameters"], [])


class TestFailureFormat(unittest.TestCase):
    def test_message_has_exception_path_and_log_tail(self):
        text = runner.failure_message(
            "UNKNOWN", command="freecad.cmd -c", path="/run/variants/a/run/result.json",
            exit_code=3, exception="TypeError: function takes exactly 1 argument (2 given)",
            result_path="/run/variants/a/run/result.json",
            worker_tail="line one\nworker.py: error: boom\n")
        self.assertIn("exception: TypeError: function takes exactly 1 argument (2 given)", text)
        self.assertIn("result: /run/variants/a/run/result.json", text)
        self.assertIn("worker.py: error: boom", text.split("worker.log:")[-1])

    def test_log_tail_keeps_whole_lines(self):
        tail = runner._log_tail("alpha\nbeta gamma\n\ndelta epsilon\n")
        self.assertEqual(tail, ["alpha", "beta gamma", "delta epsilon"])
        self.assertTrue(all(not row.endswith("\u2026") for row in tail))

    def test_result_exception_reads_worker_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.json"
            path.write_text(json.dumps({"status": "failed", "error": {
                "type": "TargetError",
                "message": "TGT_TYPE: target Body.Edge1 is an edge; select a face instead"}}))
            text = runner._result_exception(path)
        self.assertTrue(text.startswith("TargetError: TGT_TYPE"))
        self.assertIn("Body.Edge1", text)

    def test_missing_result_gives_no_result_path(self):
        text = runner.failure_message("UNKNOWN", exception="RuntimeError: boom",
                                      result_path=None)
        self.assertNotIn("result:", text)


class TestSummaryLine(unittest.TestCase):
    def test_summary_does_not_truncate_mid_word(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("run_study_t098", ROOT / "run_study.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        summary = {"failed": 1, "variants": [{
            "run_id": 1, "status": "failed", "failure_code": "T001",
            "parameters": {"Length": 15.0},
            "message": "target Body.Edge1 is an edge; select a face instead",
            "result_path": "/run/variants/a/run/result.json"}]}
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            module._print_failure_summary(summary)
        text = buffer.getvalue()
        self.assertIn("code=T001", text)
        self.assertIn("target Body.Edge1 is an edge; select a face instead", text)
        self.assertIn("/run/variants/a/run/result.json", text)


def run_study_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("run_study_t098b", ROOT / "run_study.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestStudyGuards(unittest.TestCase):
    def study(self, parameters, parts=None):
        return {"parameters": parameters,
                "parts": parts or [{"name": "Pad", "material": "Steel"}],
                "materials_file": "materials.csv"}

    def write(self, tmp, study,
              materials=("# optifem-units: stress=MPa density=kg/m3\n"
                         "name,E,nu,density,yield\nSteel,210000,0.3,7850,250\n")):
        base = Path(tmp)
        (base / "study.json").write_text(json.dumps(study))
        (base / "materials.csv").write_text(materials)
        return str(base / "study.json")

    def test_duplicate_ids_are_p011(self):
        module = run_study_module()
        with tempfile.TemporaryDirectory() as tmp:
            study = self.study([
                {"id": "Length", "binding": {"kind": "property", "object": "Pad", "property": "Length"}},
                {"id": "Length", "binding": {"kind": "property", "object": "Pad001", "property": "Length"}},
                {"id": "Length", "binding": {"kind": "property", "object": "Pad002", "property": "Length"}},
            ])
            message = module._parameter_id_check(self.write(tmp, study))
        self.assertIn("P011", message)
        self.assertIn("'Length'", message)
        self.assertIn("Pad.Length", message)
        self.assertIn("Pad002.Length", message)

    def test_unique_ids_pass(self):
        module = run_study_module()
        with tempfile.TemporaryDirectory() as tmp:
            study = self.study([
                {"id": "Pad.Length", "binding": {"kind": "property", "object": "Pad", "property": "Length"}},
                {"id": "Pad001.Length", "binding": {"kind": "property", "object": "Pad001", "property": "Length"}},
            ])
            self.assertIsNone(module._parameter_id_check(self.write(tmp, study)))

    def test_auto_fill_generates_unique_ids(self):
        from OptiFEM.ui import model
        controller = model.ParametersController()
        controller.from_study([
            {"id": "Length", "binding": {"kind": "property", "object": "Pad", "property": "Length"},
             "type": "continuous", "min": 1, "max": 2},
            {"id": "Length", "binding": {"kind": "property", "object": "Pad001", "property": "Length"},
             "type": "continuous", "min": 1, "max": 2},
            {"id": "Length", "binding": {"kind": "property", "object": "Pad002", "property": "Length"},
             "type": "continuous", "min": 1, "max": 2},
        ])
        self.assertEqual([row.name for row in controller.rows],
                         ["Length", "Pad001.Length", "Pad002.Length"])
        again = model.ParametersController()
        again.from_study([row.to_study() for row in controller.rows])
        self.assertEqual([row.name for row in again.rows],
                         ["Length", "Pad001.Length", "Pad002.Length"])

    def test_missing_material_is_p012(self):
        module = run_study_module()
        with tempfile.TemporaryDirectory() as tmp:
            study = self.study([{"id": "A", "binding": {"kind": "property", "object": "Pad",
                                                        "property": "Length"}}],
                               parts=[{"name": "Tube", "material": "Bamboo_Moso"}])
            message = module._material_check(self.write(tmp, study))
        self.assertIn("P012", message)
        self.assertIn("Bamboo_Moso", message)
        self.assertIn("Steel", message)

    def test_present_material_passes(self):
        module = run_study_module()
        with tempfile.TemporaryDirectory() as tmp:
            study = self.study([{"id": "A"}])
            self.assertIsNone(module._material_check(self.write(tmp, study)))

    def test_bad_contact_face_is_p013(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("worker_t098", ROOT / "Mod" / "OptiFEM" / "worker.py")
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        doc = doc_for(Face1=FakeFace())
        with self.assertRaises(ValueError) as caught:
            worker._validate_contacts(doc, [{"name": "C1", "part_a": "Body", "face_a": "Face9",
                                             "part_b": "Body", "face_b": "Face1"}])
        self.assertIn("P013", str(caught.exception))
        self.assertIn("Body.Face9", str(caught.exception))

    def test_contact_face_wrong_type_is_p013(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("worker_t098b", ROOT / "Mod" / "OptiFEM" / "worker.py")
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        doc = doc_for(Edge1=FakeEdge())
        with self.assertRaises(ValueError) as caught:
            worker._validate_contacts(doc, [{"name": "C1", "part_a": "Body", "face_a": "Edge1"}])
        self.assertIn("P013", str(caught.exception))
        self.assertIn("not a face", str(caught.exception))

    def test_edge_force_target_is_actionable(self):
        doc = doc_for(Edge1=FakeEdge())
        with self.assertRaises(targets.TargetError) as caught:
            targets.resolve_target(mesh(), {"kind": "face", "part": "Body",
                                            "sub": "Edge1"}, doc)
        self.assertIn("is an edge; select a face", str(caught.exception))


def qt_modules():
    for name in ("PySide2", "PySide6"):
        try:
            module = __import__(name, fromlist=["QtWidgets", "QtGui", "QtCore"])
            return module.QtWidgets, module.QtGui, module.QtCore
        except Exception:
            continue
    return None


def luminance(color):
    def channel(value):
        value = value / 255.0
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
    return 0.2126 * channel(color.red()) + 0.7152 * channel(color.green()) + 0.0722 * channel(color.blue())


def contrast(first, second):
    a, b = luminance(first), luminance(second)
    high, low = max(a, b), min(a, b)
    return (high + 0.05) / (low + 0.05)


@unittest.skipUnless(qt_modules(), "PySide2/PySide6 not available for offscreen UI tests")
class TestDarkMode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.QtWidgets, cls.QtGui, cls.QtCore = qt_modules()
        cls.app = cls.QtWidgets.QApplication.instance() or cls.QtWidgets.QApplication([])

    def panel(self, dark):
        from OptiFEM.ui import model, panels
        controller = model.ParametersController()
        controller.from_study([
            {"id": "Length", "binding": {"kind": "property", "object": "Body",
                                          "property": "Length"},
             "type": "continuous", "min": 0}])
        panel = panels.ParametersPanel(controller, None)
        palette = panel.palette()
        if dark:
            panel.setPalette(self.dark_palette())
            palette = panel.palette()
        panel.refresh()
        return panel, palette

    def dark_palette(self):
        palette = self.QtGui.QPalette()
        base = self.QtGui.QColor(32, 33, 36)
        text = self.QtGui.QColor(232, 234, 237)
        for group in (self.QtGui.QPalette.Active, self.QtGui.QPalette.Inactive,
                      self.QtGui.QPalette.Disabled):
            palette.setColor(group, self.QtGui.QPalette.Window, base)
            palette.setColor(group, self.QtGui.QPalette.Base, base)
            palette.setColor(group, self.QtGui.QPalette.Text, text)
            palette.setColor(group, self.QtGui.QPalette.WindowText, text)
            palette.setColor(group, self.QtGui.QPalette.PlaceholderText,
                             self.QtGui.QColor(154, 160, 166))
        return palette

    def check(self, panel, palette):
        item = panel.table.item(0, 2)
        self.assertTrue(item.font().italic(), "fixed row must be italic")
        brush = item.foreground()
        color = brush.color()
        back = palette.color(self.QtGui.QPalette.Base)
        if color.alpha() < 255:
            alpha = color.alphaF()
            color = self.QtGui.QColor(
                int(color.red() * alpha + back.red() * (1 - alpha)),
                int(color.green() * alpha + back.green() * (1 - alpha)),
                int(color.blue() * alpha + back.blue() * (1 - alpha)))
        ratio = contrast(color, back)
        self.assertGreaterEqual(ratio, 3.0, "fixed row contrast %.1f:1" % ratio)
        self.assertIn("[fixed: no range]", item.text())

    def test_light_palette_contrast(self):
        panel, palette = self.panel(dark=False)
        self.check(panel, palette)

    def test_dark_palette_contrast(self):
        panel, palette = self.panel(dark=True)
        self.check(panel, palette)


if __name__ == "__main__":
    unittest.main(verbosity=2)
