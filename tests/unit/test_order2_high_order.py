"""T-246 (G-138): order-2 (C3D10) meshing of thin curved parts.

Hermetic: a fake gmsh (a small Python script) stands in for gmsh, and a fake
Part module writes the STEP file. Covers the order-2 option plumbing, the
C3D10 Jacobian check, the per-part straight-sided fallback and its note, the
clear failure when that also fails, and that order 1 is unchanged.
"""

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, mesh as mesh_mod, result_signature  # noqa: E402

CORNERS = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)]
CCX_EDGES = [(0, 1), (1, 2), (2, 0), (0, 3), (1, 3), (2, 3)]


def ccx_tet10(shift=(0.0, 0.0, 0.0), corners=CORNERS):
    """One C3D10 (CalculiX order); `shift` moves the (0,1) mid-edge node."""
    points = list(corners) + [tuple((corners[a][i] + corners[b][i]) / 2.0 for i in range(3))
                              for a, b in CCX_EDGES]
    points[4] = tuple(points[4][i] + shift[i] for i in range(3))
    nodes = {i + 1: deck.Node(i + 1, *p) for i, p in enumerate(points)}
    return deck.Mesh(nodes, {1: deck.Element(1, "C3D10", tuple(range(1, 11)))})


# The fake gmsh: reads the geo it is given, logs its argv and the geo, and
# writes the mesh named by the geo's Save line. FAKE_GMSH_MODE selects the
# outcome of the curved order-2 attempt; a geo with SecondOrderLinear = 1 is
# the straight-sided attempt.
FAKE_GMSH = r'''#!/usr/bin/env python3
import json, os, re, sys
geo_name = sys.argv[1]
geo = open(geo_name).read()
mode = os.environ.get("FAKE_GMSH_MODE", "ok")
with open("fake_gmsh_calls.jsonl", "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "geo": geo}) + "\n")
save = re.search(r'Save "([^"]+)";', geo).group(1)
order = int(re.search(r"Mesh.ElementOrder = (\d);", geo).group(1))
straight = "Mesh.SecondOrderLinear = 1;" in geo
C = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)]
def write(nodes, elements):
    lines = ["$MeshFormat", "2.2 0 8", "$EndMeshFormat", "$Nodes", str(len(nodes))]
    lines += ["%d %r %r %r" % ((i + 1,) + tuple(p)) for i, p in enumerate(nodes)]
    lines += ["$EndNodes", "$Elements", str(len(elements))]
    lines += ["%d %d 2 1 1 %s" % (i + 1, t, " ".join(str(n) for n in conn))
              for i, (t, conn) in enumerate(elements)]
    lines += ["$EndElements"]
    open(save, "w").write("\n".join(lines) + "\n")
if order == 1:
    # Unit cube, 6 positive tets about the 0-6 diagonal.
    P = [(0,0,0),(1,0,0),(1,1,0),(0,1,0),(0,0,1),(1,0,1),(1,1,1),(0,1,1)]
    T = [(0,1,2,6),(0,2,3,6),(0,3,7,6),(0,7,4,6),(0,4,5,6),(0,5,1,6)]
    write([tuple(float(v) for v in p) for p in P],
          [(4, tuple(i + 1 for i in t)) for t in T])
    sys.exit(0)
if mode == "crash" and not straight:
    sys.stderr.write("Error   : Segmentation of something\n")
    sys.exit(1)
corners = list(C)
if straight and mode == "all-bad":
    corners = [C[0], C[2], C[1], C[3]]          # inverted corner tet
# gmsh Tetrahedron10 order: 4=(0,1) 5=(1,2) 6=(2,0) 7=(3,0) 8=(3,2) 9=(3,1)
edges = [(0, 1), (1, 2), (2, 0), (3, 0), (3, 2), (3, 1)]
pts = corners + [tuple((corners[a][i] + corners[b][i]) / 2.0 for i in range(3))
                 for a, b in edges]
if not straight and mode in ("inverted", "all-bad"):
    # G-138: negative only near a mid-edge node.
    pts[4] = (pts[4][0], pts[4][1], pts[4][2] + 0.3)
write(pts, [(11, tuple(range(1, 11)))])
if not straight and mode in ("gmsh-error", "inverted"):
    sys.stderr.write("Warning : Final volume mesh: worst distortion = -0.0018 "
                     "(avg = 0.96, 1 elements with jac. < 0)\n"
                     "Error   : Failed to reach critical value in pass 1 for measure(s): ScaledJac\n"
                     "Error   : Optimization failed (some measures below critical value)\n"
                     "Error   : ------------------------------\n"
                     "Error   : Mesh generation error summary\n"
                     "Error   :     3 warnings\n"
                     "Error   :     2 errors\n")
    sys.exit(1)
sys.exit(0)
'''

# Before T-246 (HEAD 1eefbc1) an order-1 part was meshed with exactly this
# geo and command; T-246 must not change either (order 1 byte-identical).
ORDER1_GEO = (
    'Merge "Body.step";\n'
    "Mesh.CharacteristicLengthMax = 8.0;\n"
    "Mesh.CharacteristicLengthMin = 2.0;\n"
    "Mesh.ElementOrder = 1;\n"
    "Mesh.Optimize = 1;\n"
    "Mesh.Algorithm3D = 1;\n"
    "Mesh 3;\n"
    'Save "Body.msh";\n'
)
# sha256 of deck.build() over the fake order-1 mesh, made with the pre-T-246
# core/mesh.py (1eefbc1) and the same fake gmsh.
ORDER1_DECK_SHA256 = "661347d18f908abfe8c84fe357d7b7a94735be1a0fdaaabce656298b360436a2"
ORDER1_META_KEYS = ["elements", "fallback_detail", "fallback_reason", "gmsh_options",
                    "mesh_attempts", "mesh_order", "mesh_order_requested",
                    "mesh_size", "mesh_size_requested", "nodes", "part_orders"]
DECK_STUDY = {"title": "t246", "materials": {"MAT": {"E": 1000.0, "nu": 0.3}}}


def python3():
    """A Python interpreter for the fake gmsh: under FreeCAD (snap, container)
    sys.executable is the FreeCAD binary, so take python3 from PATH."""
    if Path(sys.executable).name.startswith("python"):
        return sys.executable
    return shutil.which("python3") or "/usr/bin/python3"


class FakeShape:
    pass


class FakeObject:
    def __init__(self, name):
        self.Name = name
        self.Shape = FakeShape()


def fake_part_module():
    module = types.ModuleType("Part")

    def export(objects, path):
        Path(path).write_text("ISO-10303-21; fake %s\n" % objects[0].Name)
    module.export = export
    return module


class FakeGmshCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t246-"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.gmsh = self.bin / "gmsh"
        self.gmsh.write_text(FAKE_GMSH.replace("/usr/bin/env python3", python3()))
        self.gmsh.chmod(self.gmsh.stat().st_mode | stat.S_IXUSR)
        self.out = self.tmp / "run"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mesh(self, names, order, mode="ok", size=8.0):
        doc = types.SimpleNamespace(getObject=lambda name: FakeObject(name))
        with mock.patch.dict(sys.modules, {"Part": fake_part_module()}), \
                mock.patch.dict(os.environ, {"FAKE_GMSH_MODE": mode}):
            return mesh_mod.mesh(doc, list(names), {"gmsh": str(self.gmsh), "size": size,
                                                     "order": order}, self.out)

    def calls(self):
        path = self.out / "fake_gmsh_calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]


class TestOptionPlumbing(unittest.TestCase):
    def test_curved_order2_geo(self):
        geo = mesh_mod.geo_lines("P.step", "P.msh", 6.4, 2)
        self.assertIn("Mesh.ElementOrder = 2;", geo)
        self.assertIn("Mesh.HighOrderOptimize = 2;", geo)
        self.assertNotIn("Mesh.SecondOrderLinear = 1;", geo)
        # Unchanged since T-230: a curved mesh that was valid is the same mesh.
        self.assertEqual(mesh_mod.ORDER2_OPTIONS, ("Mesh.HighOrderOptimize = 2;",))
        self.assertLess(geo.index("Mesh.HighOrderOptimize = 2;"), geo.index("Mesh 3;"))

    def test_straight_order2_geo(self):
        geo = mesh_mod.geo_lines("P.step", "P.msh", 6.4, 2, straight=True)
        self.assertIn("Mesh.ElementOrder = 2;", geo)
        self.assertIn("Mesh.SecondOrderLinear = 1;", geo)
        self.assertIn("Mesh.HighOrderOptimize = 0;", geo)
        self.assertNotIn("Mesh.HighOrderOptimize = 2;", geo)
        self.assertLess(geo.index("Mesh.SecondOrderLinear = 1;"), geo.index("Mesh 3;"))

    def test_order1_geo_and_command_unchanged(self):
        geo = mesh_mod.geo_lines("Body.step", "Body.msh", 8.0, 1)
        self.assertEqual("\n".join(geo) + "\n", ORDER1_GEO)
        self.assertEqual(mesh_mod.gmsh_command("gmsh", "/x/Body_order1.geo"),
                         ["gmsh", "Body_order1.geo", "-format", "msh2", "-3"])
        self.assertEqual(mesh_mod.gmsh_command("gmsh", "/x/Body_order1.geo", 1),
                         ["gmsh", "Body_order1.geo", "-format", "msh2", "-3"])

    def test_order2_command_meshes_once(self):
        # The geo meshes and saves itself; "-3" would mesh a second time (the
        # discarded second mesh's error was G-138's exit code).
        self.assertEqual(mesh_mod.gmsh_command("gmsh", "/x/P_order2.geo", 2),
                         ["gmsh", "P_order2.geo", "-format", "msh2", "-"])

    def test_gmsh_errors_drop_summary_lines(self):
        log = ("Warning : Volume mesh: worst distortion = -1.8\n"
               "Error   : Failed to reach critical value in pass 1 for measure(s): ScaledJac\n"
               "Error   : Optimization failed (some measures below critical value)\n"
               "Error   : ------------------------------\n"
               "Error   : Mesh generation error summary\n"
               "Error   :     3 warnings\n"
               "Error   :     2 errors\n"
               "Error   : Check the full log for details\n"
               "Error   : Optimization failed (some measures below critical value)\n")
        self.assertEqual(mesh_mod.gmsh_errors(log), [
            "Failed to reach critical value in pass 1 for measure(s): ScaledJac",
            "Optimization failed (some measures below critical value)"])


class TestJacobianCheck(unittest.TestCase):
    def test_straight_sided_scores_one(self):
        for use_numpy in (True, False):
            quality = mesh_mod.c3d10_quality(ccx_tet10(), use_numpy=use_numpy)
            self.assertEqual(quality["inverted"], 0)
            self.assertAlmostEqual(quality["min_scaled_jacobian"], 1.0, places=6)
            self.assertEqual(quality["points"], 15)

    def test_mid_edge_only_inversion_is_caught(self):
        # Positive at the integration points (the T-230 check passes) but
        # negative at the mid-edge node: the G-138 element.
        mesh_data = ccx_tet10((0.0, 0.0, 0.3))
        mesh_mod.check_quality(mesh_data)
        for use_numpy in (True, False):
            quality = mesh_mod.c3d10_quality(mesh_data, use_numpy=use_numpy)
            self.assertEqual(quality["inverted"], 1)
            self.assertAlmostEqual(quality["min_scaled_jacobian"], -0.2, places=6)
            self.assertEqual(quality["worst_element"], 1)
        text = mesh_mod.quality_text(quality)
        self.assertIn("1 of 1 C3D10 elements inverted", text)
        self.assertIn("min scaled Jacobian -0.2 in element 1", text)

    def test_mildly_curved_is_valid(self):
        quality = mesh_mod.c3d10_quality(ccx_tet10((0.0, 0.0, 0.1)))
        self.assertEqual(quality["inverted"], 0)
        self.assertAlmostEqual(quality["min_scaled_jacobian"], 0.6, places=6)

    def test_inverted_corner_tet_scores_below_minus_one(self):
        corners = [CORNERS[0], CORNERS[2], CORNERS[1], CORNERS[3]]
        for use_numpy in (True, False):
            quality = mesh_mod.c3d10_quality(ccx_tet10(corners=corners), use_numpy=use_numpy)
            self.assertEqual(quality["inverted"], 1)
            self.assertLess(quality["min_scaled_jacobian"], -1.0)
            self.assertLess(quality["min_sicn"], 0.0)

    def test_numpy_and_python_agree(self):
        nodes = {}
        elements = {}
        for index, shift in enumerate([(0, 0, 0), (0.05, 0.1, 0.2), (0, 0, 0.3), (0.2, -0.1, 0)]):
            single = ccx_tet10(shift)
            offset = 10 * index
            for nid, node in single.nodes.items():
                nodes[nid + offset] = deck.Node(nid + offset, node.x + 3 * index, node.y, node.z)
            elements[index + 1] = deck.Element(index + 1, "C3D10",
                                               tuple(n + offset for n in range(1, 11)))
        mesh_data = deck.Mesh(nodes, elements)
        a = mesh_mod.c3d10_quality(mesh_data, use_numpy=True)
        b = mesh_mod.c3d10_quality(mesh_data, use_numpy=False)
        self.assertEqual(a["inverted"], b["inverted"])
        self.assertEqual(a["worst_element"], b["worst_element"])
        self.assertAlmostEqual(a["min_scaled_jacobian"], b["min_scaled_jacobian"], places=5)
        self.assertAlmostEqual(a["min_sicn"], b["min_sicn"], places=5)

    def test_regular_tet_sicn_is_one(self):
        nodes = [deck.Node(1, 0.0, 0.0, 0.0), deck.Node(2, 1.0, 0.0, 0.0),
                 deck.Node(3, 0.5, 3 ** 0.5 / 2, 0.0),
                 deck.Node(4, 0.5, 3 ** 0.5 / 6, (2.0 / 3.0) ** 0.5)]
        self.assertAlmostEqual(mesh_mod.corner_sicn(*nodes), 1.0, places=9)
        self.assertAlmostEqual(mesh_mod.corner_sicn(nodes[0], nodes[2], nodes[1], nodes[3]),
                               -1.0, places=9)

    def test_linear_mesh_has_no_c3d10(self):
        nodes = {i + 1: deck.Node(i + 1, *p) for i, p in enumerate(CORNERS)}
        quality = mesh_mod.c3d10_quality(
            deck.Mesh(nodes, {1: deck.Element(1, "C3D4", (1, 2, 3, 4))}))
        self.assertEqual(quality["elements"], 0)
        self.assertEqual(quality["inverted"], 0)


class TestOrder2Fallback(FakeGmshCase):
    def test_valid_curved_mesh_is_kept(self):
        report = self.mesh(["Plate_Left"], 2, "ok")
        self.assertEqual(report.order, 2)
        self.assertEqual(report.part_high_order, {"Plate_Left": "curved"})
        self.assertEqual(report.part_notes, {})
        self.assertEqual(report.messages, [])
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], ["Plate_Left_order2.geo", "-format", "msh2", "-"])
        meta = report.result_metadata()
        self.assertEqual(meta["high_order"], {"Plate_Left": "curved"})
        self.assertEqual(meta["part_notes"], {})
        self.assertEqual(meta["part_quality"]["Plate_Left"]["inverted"], 0)
        self.assertEqual(meta["mesh_order"], 2)
        self.assertEqual(meta["fallback_reason"], "")

    def test_inverted_curved_part_is_meshed_straight_sided_with_a_note(self):
        report = self.mesh(["Bamboo_Long", "Plate_Left"], 2, "inverted")
        note = "straight-sided C3D10 (curved high-order elements inverted)"
        self.assertEqual(note, mesh_mod.STRAIGHT_NOTE)
        self.assertEqual(report.order, 2)
        self.assertEqual(report.requested_order, 2)
        self.assertEqual(report.part_orders, {"Bamboo_Long": 2, "Plate_Left": 2})
        self.assertEqual(report.part_high_order,
                         {"Bamboo_Long": "straight-sided", "Plate_Left": "straight-sided"})
        self.assertEqual(report.part_notes["Plate_Left"], note)
        self.assertIn("Plate_Left: " + note, report.messages)
        self.assertEqual({e.type for e in report.mesh.elements.values()}, {"C3D10"})
        attempts = [a for a in report.attempts if a["part"] == "Plate_Left"]
        self.assertEqual([(a["high_order"], a["ok"]) for a in attempts],
                         [("curved", False), ("straight-sided", True)])
        self.assertIn("C3D10 elements inverted", attempts[0]["error"])
        self.assertIn("Mesh.SecondOrderLinear = 1;", attempts[1]["options"])
        self.assertIn("Mesh.SecondOrderLinear = 1;", report.gmsh_options)
        meta = report.result_metadata()
        self.assertEqual(meta["part_notes"]["Plate_Left"], note)
        self.assertEqual(meta["mesh_order"], 2)
        self.assertEqual(meta["fallback_reason"], "")      # the order did not change
        self.assertEqual(meta["part_quality"]["Plate_Left"]["min_scaled_jacobian"], 1.0)
        argv = [call["argv"] for call in self.calls()]
        self.assertIn(["Plate_Left_order2_straight.geo", "-format", "msh2", "-"], argv)
        mesh_mod.check_quality(report.mesh)

    def test_gmsh_error_with_a_valid_curved_mesh_still_falls_back(self):
        report = self.mesh(["Plate_Left"], 2, "gmsh-error")
        self.assertEqual(report.part_high_order, {"Plate_Left": "straight-sided"})
        self.assertEqual(report.part_notes["Plate_Left"], mesh_mod.STRAIGHT_NOTE_GMSH)
        attempt = report.attempts[0]
        self.assertIn("gmsh exit 1", attempt["error"])
        self.assertIn("Optimization failed", attempt["error"])

    def test_no_mesh_written_falls_back(self):
        report = self.mesh(["Plate_Left"], 2, "crash")
        self.assertEqual(report.part_high_order, {"Plate_Left": "straight-sided"})
        self.assertIn("no mesh written", report.attempts[0]["error"])

    def test_both_attempts_fail_with_a_clear_message(self):
        with self.assertRaises(mesh_mod.MeshError) as ctx:
            self.mesh(["Plate_Left"], 2, "all-bad", size=6.4)
        text = str(ctx.exception)
        self.assertIn("order-2 mesh failed for Plate_Left at 6.4 mm", text)
        self.assertIn("curved C3D10: 1 of 1 C3D10 elements inverted", text)
        self.assertIn("straight-sided C3D10: 1 of 1 C3D10 elements inverted", text)
        self.assertIn("min scaled Jacobian", text)
        self.assertIn("the element order is not changed", text)
        # Never an order-1 attempt.
        self.assertTrue(all("Mesh.ElementOrder = 2;" in call["geo"] for call in self.calls()))
        # The runner classifies it as a meshing failure (M001).
        from OptiFEM.core import runner
        self.assertTrue(any(word in text.lower() for word in dict(runner.FAILURE_PATTERNS)["M001"]))


class TestOrder1Unchanged(FakeGmshCase):
    def test_order1_geo_command_and_deck_are_byte_identical(self):
        report = self.mesh(["Body"], 1)
        self.assertEqual((self.out / "Body_order1.geo").read_text(), ORDER1_GEO)
        self.assertEqual(self.calls()[0]["argv"], ["Body_order1.geo", "-format", "msh2", "-3"])
        self.assertEqual(len(self.calls()), 1)
        deck_text = deck.build(DECK_STUDY, mesh=report.mesh)
        self.assertEqual(hashlib.sha256(deck_text.encode("utf-8")).hexdigest(),
                         ORDER1_DECK_SHA256)
        meta = report.result_metadata()
        self.assertEqual(sorted(meta), ORDER1_META_KEYS)
        self.assertEqual(report.part_high_order, {})
        self.assertEqual(report.messages, [])
        self.assertFalse((self.out / "Body_order2.geo").exists())

    def test_order1_quality_failure_is_still_raised(self):
        with mock.patch.object(mesh_mod, "check_quality",
                               side_effect=mesh_mod.MeshError("nonpositive/inverted Jacobian")):
            with self.assertRaises(mesh_mod.MeshError):
                self.mesh(["Body"], 1)
        self.assertEqual(len(self.calls()), 1)


class TestSignature(unittest.TestCase):
    """T-246 decision: the curved order-2 options are unchanged and the
    straight-sided fallback only replaces parts that failed before (no stored
    result), so the mesh signature (size, order) is not changed and existing
    signatures and stored results stay valid."""

    def test_signature_of_an_order2_job_is_unchanged(self):
        job = {"mesh": {"size": 6.4, "order": 2}}
        self.assertEqual(result_signature.mesh_key(job["mesh"]), {"size": 6.4, "order": 2})
        self.assertEqual(result_signature.VERSION, 1)

    def test_g138_failed_signature_still_names_the_same_mesh(self):
        # The failed G-138 L2 result (conv125, 791b457d...) recorded this mesh
        # component; a re-run with T-246 must find the same signature.
        component = result_signature.canonical(
            result_signature.mesh_key({"size": 6.4, "order": 2}))
        self.assertEqual(component,
                         "55ef68a5980b03849aa5e4f51718e60736aa8d9d40ef1e6f7bb013c826433f33")


class TestWorkerMeshMeta(FakeGmshCase):
    """mesh_meta.json (written before the solver starts) carries the note."""

    def worker(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "optifem_worker_t246", ROOT / "Mod" / "OptiFEM" / "worker.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_note_in_mesh_meta(self):
        worker = self.worker()
        report = self.mesh(["Plate_Left"], 2, "inverted")
        with mock.patch.object(worker, "_cad_volumes", return_value={}):
            worker._write_mesh_meta(self.out, None, {}, report)
        meta = json.loads((self.out / "mesh_meta.json").read_text())
        self.assertEqual(meta["high_order"], {"Plate_Left": "straight-sided"})
        self.assertEqual(meta["part_notes"], {"Plate_Left": mesh_mod.STRAIGHT_NOTE})
        self.assertEqual(meta["mesh_order"], 2)

    def test_order1_mesh_meta_unchanged(self):
        worker = self.worker()
        report = self.mesh(["Body"], 1)
        with mock.patch.object(worker, "_cad_volumes", return_value={}):
            worker._write_mesh_meta(self.out, None, {}, report)
        meta = json.loads((self.out / "mesh_meta.json").read_text())
        self.assertEqual(sorted(meta), ["contact", "elements", "mesh_order", "mesh_size",
                                        "nodes", "volume_mm3"])


if __name__ == "__main__":
    unittest.main()
