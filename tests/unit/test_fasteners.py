"""T-255 (F-08): bolt pretension - the fastener entry, the mesh surgery, the deck cards, the
worker job (beam and solid mode), the result block and the study.json / CLI wiring.

Hermetic: synthetic hexahedral columns, no FreeCAD, no ccx. The solve-gated check is
tests/golden/test_joint_bolt.py.
"""

import importlib.util
import json
import math
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, extract, fasteners, runner  # noqa: E402
from OptiFEM.core import study as study_mod  # noqa: E402

PRELOAD = 20200.0


def column(levels=3, half=1.0, base=0):
    """A bar of `levels` stacked C3D8 elements, square cross-section 2*half, z = 0..levels.
    Returns (Mesh, [element ids])."""
    nodes, elements = {}, {}
    corners = [(-half, -half), (half, -half), (half, half), (-half, half)]
    for z in range(levels + 1):
        for k, (x, y) in enumerate(corners):
            nid = base + z * 4 + k + 1
            nodes[nid] = deck.Node(nid, x, y, float(z))
    ids = []
    for z in range(levels):
        eid = base + z + 1
        ring = [base + z * 4 + k + 1 for k in range(4)]
        upper = [base + (z + 1) * 4 + k + 1 for k in range(4)]
        elements[eid] = deck.Element(eid, "C3D8", tuple(ring + upper))
        ids.append(eid)
    return deck.Mesh(nodes, elements), ids


HEX_TO_TETS = ((0, 1, 2, 6), (0, 2, 3, 6), (0, 3, 7, 6), (0, 7, 4, 6), (0, 4, 5, 6), (0, 5, 1, 6))


def tet_column(levels=3, half=1.0, base=0):
    """column() with C3D4 elements: every level is split into six tets (T-257: split_cut
    classifies by the tet corner nodes, so a solid bolt body must be tetrahedral).
    Returns (Mesh, [element ids]); level k holds ids base + 6k + 1 .. base + 6k + 6."""
    hexes, _ = column(levels, half, base)
    elements, ids = {}, []
    for level in range(levels):
        nodes = hexes.elements[base + level + 1].nodes
        for k, corners in enumerate(HEX_TO_TETS):
            eid = base + 6 * level + k + 1
            elements[eid] = deck.Element(eid, "C3D4", tuple(nodes[c] for c in corners))
            ids.append(eid)
    return deck.Mesh(hexes.nodes, elements), ids


def clamped_bolt(levels=5, clamp_from=1.0, clamp_levels=2):
    """A tetrahedral bolt body 'Bolt' (z 0..levels) through a hexahedral 'Clamp' part
    (z clamp_from .. clamp_from + clamp_levels): the bearing planes are the Clamp's end
    faces, so the grip is not the whole bolt."""
    bolt, bolt_ids = tet_column(levels)
    clamp, clamp_ids = column(clamp_levels, base=100)
    nodes = dict(bolt.nodes)
    for nid, node in clamp.nodes.items():
        nodes[nid] = deck.Node(nid, node.x, node.y, node.z + clamp_from)
    elements = dict(bolt.elements)
    elements.update(clamp.elements)
    mesh = deck.Mesh(nodes, elements)
    mesh.add_element_set("Bolt", bolt_ids)
    mesh.add_element_set("Clamp", clamp_ids)
    return mesh, bolt_ids


def stacked_plates():
    """Plate_Lower (z 0..1) and Plate_Upper (z 1..2), nodes not shared (tie-style)."""
    lower, lower_ids = column(1)
    upper, upper_ids = column(1, base=100)
    for nid, node in list(upper.nodes.items()):
        upper.nodes[nid] = deck.Node(nid, node.x, node.y, node.z + 1.0)
    nodes = dict(lower.nodes)
    nodes.update(upper.nodes)
    elements = dict(lower.elements)
    for eid, element in upper.elements.items():
        elements[eid + 10] = deck.Element(eid + 10, element.type, element.nodes)
    mesh = deck.Mesh(nodes, elements)
    mesh.add_element_set("Plate_Lower", lower_ids)
    mesh.add_element_set("Plate_Upper", [eid + 10 for eid in upper_ids])
    return mesh


def entry(**changes):
    row = {"name": "B1", "mode": "beam", "diameter": 10.0, "washer_diameter": 20.0,
           "hole_diameter": 11.0, "preload_N": PRELOAD, "axis": [0, 0, -1],
           "position": [0, 0, 2], "bearing_parts": ["Plate_Lower", "Plate_Upper"]}
    row.update(changes)
    return row


class TestEntry(unittest.TestCase):
    def test_force_torque_and_proof_preloads(self):
        self.assertEqual(fasteners.normalize(entry())["preload_N"], PRELOAD)
        torque = fasteners.normalize(entry(preload_N=None, torque_Nm=40.4))
        self.assertAlmostEqual(torque["preload_N"], 40.4 * 1000.0 / (0.2 * 10.0))
        self.assertIn("K=0.2", torque["preload_basis"])
        proof = fasteners.normalize(entry(preload_N=None, proof_fraction=0.7, proof_MPa=450.0))
        self.assertAlmostEqual(proof["preload_N"], 0.7 * 450.0 * fasteners.stress_area(10.0))
        self.assertAlmostEqual(fasteners.stress_area(10.0), 58.0, delta=0.1)

    def test_exactly_one_preload_form(self):
        for row in (entry(preload_N=None), entry(torque_Nm=10.0),
                    entry(preload_N=None, proof_fraction=0.7),      # proof_MPa missing
                    entry(preload_N=-5.0)):
            with self.assertRaises(fasteners.FastenerError) as raised:
                fasteners.normalize(row)
            self.assertIn("F001", str(raised.exception))

    def test_defaults(self):
        bolt = fasteners.normalize(entry(washer_diameter=None, hole_diameter=None, name=None,
                                         bearing_parts=None))
        self.assertEqual(bolt["washer_diameter"], 20.0)           # M10 washer
        self.assertAlmostEqual(bolt["hole_diameter"], 11.25)
        self.assertEqual(bolt["material"], fasteners.DEFAULT_MATERIAL)
        self.assertEqual(bolt["name"], "bolt_1")
        self.assertEqual(bolt["axis"], [0.0, 0.0, -1.0])

    def test_axis_is_normalised_and_needs_a_position(self):
        self.assertEqual(fasteners.normalize(entry(axis=[0, 0, -5]))["axis"], [0.0, 0.0, -1.0])
        with self.assertRaises(fasteners.FastenerError):
            fasteners.normalize(entry(position=None))
        with self.assertRaises(fasteners.FastenerError):
            fasteners.normalize(entry(axis=[0, 0, 0]))
        with self.assertRaises(fasteners.FastenerError):
            fasteners.normalize(entry(axis=None, position=None))      # nor axis_of

    def test_axis_of_and_solid_part(self):
        bolt = fasteners.normalize(entry(axis=None, position=None, axis_of="Sleeve"))
        self.assertEqual(bolt["axis_of"], "Sleeve")
        with self.assertRaises(fasteners.FastenerError):
            fasteners.normalize(entry(mode="solid"))                  # no part
        solid = fasteners.normalize(entry(mode="solid", part="Bolt", axis=None, position=None))
        self.assertEqual(solid["axis_of"], "Bolt")

    def test_bad_mode_diameter_washer(self):
        for row in (entry(mode="rigid"), entry(diameter=0), entry(diameter="x"),
                    entry(washer_diameter=9.0)):
            with self.assertRaises(fasteners.FastenerError):
                fasteners.normalize(row)

    def test_legacy_placeholder_rows_are_ignored(self):
        legacy = {"part": "Bolt", "preload_N": 20200.0, "pretension": True}
        self.assertFalse(fasteners.is_fastener(legacy))
        self.assertEqual(fasteners.problems({"bolts": [legacy]}), [])
        self.assertEqual(fasteners.active_bolts({"bolts": [legacy]}), [])
        self.assertEqual(fasteners.active_bolts({}), [])

    def test_one_fastener_per_study(self):
        found = fasteners.problems({"bolts": [entry(), entry(name="B2")]})
        self.assertEqual(len(found), 1)
        self.assertIn("only one fastener", found[0])
        with self.assertRaises(fasteners.FastenerError):
            fasteners.active_bolts({"bolts": [entry(), entry(name="B2")]})

    def test_hand_calc(self):
        calc = fasteners.hand_calc(entry())
        self.assertAlmostEqual(calc["shank_stress_MPa"], PRELOAD / (math.pi * 25.0))
        self.assertAlmostEqual(calc["bearing_pressure_MPa"],
                               PRELOAD / (math.pi / 4.0 * (400.0 - 121.0)))
        self.assertAlmostEqual(calc["shank_stress_MPa"], 257.2, delta=0.1)
        self.assertAlmostEqual(calc["bearing_pressure_MPa"], 92.2, delta=0.1)


class TestJobWiring(unittest.TestCase):
    def test_attach_to_job_adds_bolt_and_material(self):
        job = {"materials": {"Steel": {"E": 210000.0}}}
        study = {"bolts": [entry(material="Bolt Steel")]}
        fasteners.attach_to_job(job, study, {"Bolt Steel": {"E": 200000.0, "nu": 0.3}})
        self.assertEqual(job["bolts"][0]["preload_N"], PRELOAD)
        self.assertEqual(job["materials"]["Bolt Steel"]["E"], 200000.0)

    def test_attach_to_job_missing_material_is_p012(self):
        with self.assertRaises(fasteners.FastenerError) as raised:
            fasteners.attach_to_job({"materials": {}}, {"bolts": [entry()]}, {})
        self.assertIn("P012", str(raised.exception))

    def test_attach_to_job_is_a_noop_without_fasteners(self):
        job = {"materials": {}}
        self.assertIs(fasteners.attach_to_job(job, {"bolts": []}), job)
        self.assertNotIn("bolts", job)


CSV_TEXT = ("# optifem-units: stress=MPa density=kg/m3\n"
            "name,E,nu,density,yield\n"
            "Steel,210000,0.3,7850,250\n"
            "Bolt Steel,200000,0.3,7850,640\n")


class TestRunnerWiring(unittest.TestCase):
    """T-257: job["bolts"] comes from core.runner._job_from (the normal path, no patching)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t257-"))
        (self.tmp / "materials.csv").write_text(CSV_TEXT)
        (self.tmp / "model.FCStd").write_bytes(b"model-bytes")
        self.model = self.tmp / "model.FCStd"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def study(self, bolts=None):
        data = {"name": "t257", "materials_file": "materials.csv",
                "parts": [{"name": "Plate", "role": "structure", "material": "Steel"}],
                "material": {"name": "Steel", "E": 210000.0, "nu": 0.3, "density": 7850.0,
                             "yield": 250.0}}
        if bolts is not None:
            data["bolts"] = bolts
        return data

    def job(self, study):
        return runner.study_to_job(study, {}, self.model, self.tmp / "w")

    def test_study_to_job_carries_the_normalized_bolt_and_its_material(self):
        job = self.job(self.study([entry(material="Bolt Steel")]))
        self.assertEqual(len(job["bolts"]), 1)
        self.assertEqual(job["bolts"][0]["name"], "B1")
        self.assertEqual(job["bolts"][0]["preload_N"], PRELOAD)          # normalized
        self.assertIn("preload_basis", job["bolts"][0])
        self.assertEqual(job["materials"]["Bolt Steel"]["E"], 200000.0)

    def test_no_bolts_no_key_and_legacy_rows_are_ignored(self):
        self.assertNotIn("bolts", self.job(self.study()))
        self.assertNotIn("bolts", self.job(self.study([])))
        self.assertNotIn("bolts", self.job(self.study([{"part": "Old", "preload_N": 1.0}])))

    def test_missing_bolt_material_is_p012(self):
        with self.assertRaises(fasteners.FastenerError) as raised:
            self.job(self.study([entry(material="Nope")]))
        self.assertIn("P012", str(raised.exception))

    def test_signature_includes_bolts(self):
        sig = importlib.import_module("OptiFEM.core.result_signature")
        plain = sig.for_study(self.study(), self.model, mesh={"size": 5.0, "order": 1})
        bolted = sig.for_study(self.study([entry(material="Bolt Steel")]), self.model,
                               mesh={"size": 5.0, "order": 1})
        heavier = sig.for_study(self.study([entry(material="Bolt Steel", preload_N=30000.0)]),
                                self.model, mesh={"size": 5.0, "order": 1})
        self.assertNotEqual(plain["components"]["inputs"], bolted["components"]["inputs"])
        self.assertNotEqual(bolted["signature"], heavier["signature"])

    def test_signature_does_not_depend_on_which_module_was_imported_first(self):
        """The reviewer's concern: a monkeypatch made the hash depend on import order.
        Fresh interpreters: one imports only core.offload then result_signature (the
        offload package path), one imports cli.run_study first, one runner first; all
        must print the same bolt-study signature, and it must contain the bolts."""
        import subprocess
        study = self.study([entry(material="Bolt Steel")])
        study_path = self.tmp / "study.json"
        study_path.write_text(json.dumps(study))
        template = (
            "import sys, json\n"
            "sys.path[:0] = [%(root)r, %(mod)r]\n"
            "%(imports)s\n"
            "from OptiFEM.core import result_signature as rs\n"
            "study = json.load(open(%(study)r))\n"
            "info = rs.for_study(study, %(model)r, mesh={'size': 5.0, 'order': 1})\n"
            "print(info['signature'], info['components']['inputs'])\n")
        outputs = {}
        for label, imports in (
                ("offload", "from OptiFEM.core import offload"),
                ("runner", "from OptiFEM.core import runner"),
                ("run_study", "from OptiFEM.cli import run_study"),
                ("signature_only", "")):
            code = template % {"root": str(ROOT), "mod": str(ROOT / "Mod"), "imports": imports,
                               "study": str(study_path), "model": str(self.model)}
            done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                  cwd=str(self.tmp), timeout=120)
            self.assertEqual(done.returncode, 0, "%s: %s" % (label, done.stderr[-600:]))
            outputs[label] = done.stdout.strip()
        self.assertEqual(len(set(outputs.values())), 1, outputs)
        plain = self.study()
        (self.tmp / "plain.json").write_text(json.dumps(plain))
        code = template % {"root": str(ROOT), "mod": str(ROOT / "Mod"), "imports": "",
                           "study": str(self.tmp / "plain.json"), "model": str(self.model)}
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              cwd=str(self.tmp), timeout=120)
        self.assertNotEqual(done.stdout.strip(), outputs["offload"])


class TestMeshSurgery(unittest.TestCase):
    def test_bearing_nodes_pick_the_two_outer_planes_within_the_washer(self):
        mesh = stacked_plates()
        candidates = set(mesh.nodes)
        head, nut, t_head, t_nut = fasteners.bearing_nodes(
            mesh, candidates, [0, 0, 0], [0, 0, 1], 2.0)
        self.assertEqual((t_head, t_nut), (0.0, 2.0))
        self.assertEqual(len(head), 4)
        self.assertEqual(len(nut), 4)
        self.assertTrue(all(mesh.nodes[n].z == 0.0 for n in head))
        self.assertTrue(all(mesh.nodes[n].z == 2.0 for n in nut))

    def test_bearing_nodes_outside_the_washer_are_not_candidates(self):
        mesh = stacked_plates()
        head, nut, _, _ = fasteners.bearing_nodes(mesh, set(mesh.nodes), [0, 0, 0], [0, 0, 1], 0.5)
        self.assertEqual((head, nut), (set(), set()))

    def test_beam_bolt_cards(self):
        mesh = stacked_plates()
        bolt = fasteners.normalize(entry())
        head = {n for n, node in mesh.nodes.items() if node.z == 2.0}
        nut = {n for n, node in mesh.nodes.items() if node.z == 0.0}
        beam, beam_nodes = fasteners.beam_bolt_cards(
            mesh, bolt, [0, 0, 2], [0, 0, -1], 0.0, 2.0, head, nut, PRELOAD)
        self.assertEqual(beam["section_type"], "CIRC")
        self.assertEqual(beam["section"], [5.0])
        self.assertGreater(beam["element"], max(mesh.elements))      # no element id clash
        self.assertEqual(beam["control"], fasteners.CONTROL_NODE)
        self.assertEqual(mesh.node_sets["BEAR_TOP"], nut)
        self.assertEqual(mesh.node_sets["BEAR_BOT"], head)
        ids = {beam["element"], beam["element_top"], beam["element_bot"]}
        self.assertEqual(len(ids), 3)
        self.assertEqual(beam_nodes[beam["nodes"][0]], (0.0, 0.0, 2.0))
        dot = sum(a * b for a, b in zip(beam["direction"], [0, 0, -1]))
        self.assertAlmostEqual(dot, 0.0)                              # section axis is normal

    def test_split_cut_duplicates_the_shared_nodes_only(self):
        mesh, ids = tet_column(3)
        before = len(mesh.nodes)
        split, n_a, n_b = fasteners.split_cut(mesh, ids, [0, 0, 0], [0, 0, 1], 2.0, PRELOAD)
        self.assertEqual((n_a, n_b), (12, 6))
        self.assertEqual(len(split["pairs"]), 4)                      # the z = 2 ring
        self.assertEqual(len(mesh.nodes), before + 4)
        self.assertEqual(len(mesh.node_sets["BOLT_CUT_B"]), 4)
        pairs = dict(split["pairs"])
        # the top level now sits on the copies, the lower two keep the originals
        for eid in ids[12:]:
            ring = [n for n in mesh.elements[eid].nodes if mesh.nodes[n].z == 2.0]
            self.assertTrue(set(ring) <= set(pairs.values()))
        for eid in ids[:12]:
            ring = [n for n in mesh.elements[eid].nodes if mesh.nodes[n].z == 2.0]
            self.assertTrue(set(ring) <= set(pairs))
        for old, new in pairs.items():
            self.assertEqual((mesh.nodes[old].x, mesh.nodes[old].y, mesh.nodes[old].z),
                             (mesh.nodes[new].x, mesh.nodes[new].y, mesh.nodes[new].z))
        self.assertEqual(split["preload_N"], PRELOAD)
        self.assertEqual(split["control"], fasteners.CONTROL_NODE)

    def test_split_cut_copies_follow_node_sets(self):
        mesh, ids = tet_column(3)
        mesh.add_node_set("TOP_FACE", [n for n, node in mesh.nodes.items() if node.z == 3.0])
        mesh.add_node_set("CUT_RING", [n for n, node in mesh.nodes.items() if node.z == 2.0])
        fasteners.split_cut(mesh, ids, [0, 0, 0], [0, 0, 1], 2.0, PRELOAD)
        self.assertEqual(len(mesh.node_sets["TOP_FACE"]), 4)
        self.assertEqual(len(mesh.node_sets["CUT_RING"]), 8)          # originals + copies

    def test_split_cut_that_misses_the_body_is_refused(self):
        mesh, ids = tet_column(3)
        with self.assertRaises(fasteners.FastenerError):
            fasteners.split_cut(mesh, ids, [0, 0, 0], [0, 0, 1], 10.0, PRELOAD)

    def test_split_cut_refuses_a_colliding_control_node(self):
        mesh, ids = tet_column(3)
        with self.assertRaises(fasteners.FastenerError):
            fasteners.split_cut(mesh, ids, [0, 0, 0], [0, 0, 1], 2.0, PRELOAD, control=3)

    def test_split_cut_refuses_non_tetrahedral_elements(self):
        """T-257: nodes[:4] are the tet corners only for C3D4/C3D10; a hex or wedge would
        silently give a wrong centroid, so it is an error."""
        for kind, count in (("C3D8", 8), ("C3D6", 6), ("C3D20", 20)):
            mesh, ids = tet_column(3)
            first = ids[0]
            nodes = tuple(list(mesh.elements[first].nodes) * 8)[:count]
            mesh.elements[first] = deck.Element(first, kind, nodes)
            with self.assertRaises(fasteners.FastenerError) as raised:
                fasteners.split_cut(mesh, ids, [0, 0, 0], [0, 0, 1], 2.0, PRELOAD)
            self.assertIn("F001", str(raised.exception))
            self.assertIn(kind, str(raised.exception))
            self.assertIn("C3D4", str(raised.exception))

    def test_split_cut_accepts_c3d10(self):
        mesh, ids = tet_column(3)
        for eid in ids:
            element = mesh.elements[eid]
            mesh.elements[eid] = deck.Element(eid, "C3D10", element.nodes + element.nodes[:6])
        split, n_a, n_b = fasteners.split_cut(mesh, ids, [0, 0, 0], [0, 0, 1], 2.0, PRELOAD)
        self.assertEqual((n_a, n_b), (12, 6))


class TestDeck(unittest.TestCase):
    def base_study(self, **extra):
        study = {"title": "t", "materials": {"Steel": {"E": 210000.0, "nu": 0.3}},
                 "part_materials": {}, "steps": [{"loads": [], "boundaries": []}],
                 "pretensions": [], "surfaces": [], "beam_bolt": None}
        study.update(extra)
        return study

    def test_circular_beam_section_takes_one_radius(self):
        mesh = stacked_plates()
        bolt = fasteners.normalize(entry(material="Steel"))
        head = {n for n, node in mesh.nodes.items() if node.z == 2.0}
        nut = {n for n, node in mesh.nodes.items() if node.z == 0.0}
        beam, beam_nodes = fasteners.beam_bolt_cards(
            mesh, bolt, [0, 0, 2], [0, 0, -1], 0.0, 2.0, head, nut, PRELOAD)
        text = deck.build(self.base_study(beam_bolt=beam, beam_nodes=beam_nodes), mesh=mesh)
        self.assertIn("*BEAM SECTION, ELSET=EBEAM, MATERIAL=Steel, SECTION=CIRC\n5\n", text)
        self.assertIn("*PRE-TENSION SECTION, ELEMENT=%d" % beam["element"], text)
        self.assertEqual(text.count("*DISTRIBUTING COUPLING"), 2)

    def test_bad_beam_section_type_is_a_deck_error(self):
        mesh = stacked_plates()
        bolt = fasteners.normalize(entry(material="Steel"))
        head = {n for n, node in mesh.nodes.items() if node.z == 2.0}
        nut = {n for n, node in mesh.nodes.items() if node.z == 0.0}
        beam, beam_nodes = fasteners.beam_bolt_cards(
            mesh, bolt, [0, 0, 2], [0, 0, -1], 0.0, 2.0, head, nut, PRELOAD)
        beam["section_type"] = "BOX"
        with self.assertRaises(deck.DeckError):
            deck.build(self.base_study(beam_bolt=beam, beam_nodes=beam_nodes), mesh=mesh)

    def split_text(self, axis, t_cut=2.0):
        mesh, ids = tet_column(3)
        split, _, _ = fasteners.split_cut(mesh, ids, [0, 0, 0], axis, t_cut, PRELOAD)
        study = self.base_study(split_bolt=split,
                                beam_nodes={fasteners.CONTROL_NODE: (0.0, 0.0, 1.5)})
        mesh.add_element_set("Bolt", ids)
        study["part_materials"] = {"Bolt": "Steel"}
        return deck.build(study, mesh=mesh), split

    def test_split_bolt_equations_and_steps(self):
        text, split = self.split_text([0, 0, 1])
        self.assertIn("*BOUNDARY\n%d, 2, 3" % fasteners.CONTROL_NODE, text)
        # 4 pairs: the axial DOF carries the control node, x and y are plain ties
        self.assertEqual(text.count("*EQUATION"), 12)
        a, b = split["pairs"][0]
        self.assertIn("%d, 3, 1., %d, 3, -1., %d, 1, 1\n" % (b, a, fasteners.CONTROL_NODE), text)
        self.assertIn("%d, 1, 1., %d, 1, -1.\n" % (b, a), text)
        self.assertIn("*CLOAD\n%d, 1, 20200\n" % fasteners.CONTROL_NODE, text)
        self.assertEqual(text.count("*NODE PRINT, NSET=BOLT_CUT_B, TOTALS=YES"), 3)   # preload, hold, load step
        self.assertNotIn("*PRE-TENSION SECTION", text)

    def test_split_bolt_negative_axis_flips_the_control_coefficient(self):
        text, split = self.split_text([0, 0, -1], -2.0)
        a, b = split["pairs"][0]
        self.assertIn("%d, 3, 1., %d, 3, -1., %d, 1, -1\n" % (b, a, fasteners.CONTROL_NODE), text)


class TestWorker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saved = {name: module for name, module in sys.modules.items()
                     if name == "OptiFEM" or name.startswith("OptiFEM.")}
        spec = importlib.util.spec_from_file_location(
            "worker_t255", ROOT / "Mod" / "OptiFEM" / "worker.py")
        cls.worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.worker)
        # the worker purged OptiFEM from sys.modules; use ITS copy of the helpers
        cls.fasteners = cls.worker.fasteners

    @classmethod
    def tearDownClass(cls):
        # put the modules the other tests imported back (the worker replaced them)
        for name in [n for n in sys.modules if n == "OptiFEM" or n.startswith("OptiFEM.")]:
            del sys.modules[name]
        sys.modules.update(cls.saved)

    def part(self, name):
        return types.SimpleNamespace(name=name, object=None)

    def test_legacy_beam_bolt_element_ids_clear_the_mesh_ids(self):
        """T-257: the legacy pretension dict's beam element used the fixed id 9001 and
        collided with any mesh of more than 9000 elements (ccx: 'element 9102 is already
        defined'); the ids now sit above every mesh element id."""
        shaft, shaft_ids = column(3, base=9500)          # the bolt part, ids above 9000
        plate_a, a_ids = column(1, base=9600)            # z 0..1
        plate_b, b_ids = column(1, base=9700)            # z 2..3 after the shift
        nodes = dict(shaft.nodes)
        nodes.update(plate_a.nodes)
        for nid, node in plate_b.nodes.items():
            nodes[nid] = deck.Node(nid, node.x, node.y, node.z + 2.0)
        elements = dict(shaft.elements)
        elements.update(plate_a.elements)
        elements.update(plate_b.elements)
        mesh = deck.Mesh(nodes, elements)
        mesh.add_element_set("Bolt", shaft_ids)
        mesh.add_element_set("Plate_A", a_ids)
        mesh.add_element_set("Plate_B", b_ids)
        beam, _ = self.worker._build_beam_bolt(
            mesh, {"part": "Bolt", "preload_N": 1000.0, "normal": [0, 0, 1],
                   "bearing_radius": 5.0}, None)
        used = [beam["element"], beam["element_top"], beam["element_bot"]]
        self.assertEqual(len(set(used)), 3)
        self.assertGreater(min(used), max(mesh.elements))

    def test_beam_mode_builds_the_cards_from_the_bearing_planes(self):
        mesh = stacked_plates()
        bolt = self.fasteners.normalize(entry())
        pretensions, surfaces, beam, nodes, info, split = self.worker._build_job_bolt(
            mesh, bolt, [self.part("Plate_Lower"), self.part("Plate_Upper")])
        self.assertEqual((pretensions, surfaces, split), ([], [], None))
        self.assertEqual(beam["preload_N"], PRELOAD)
        self.assertEqual(beam["section"], [5.0])
        self.assertEqual(info["mode"], "beam")
        self.assertAlmostEqual(info["grip_length_mm"], 2.0)
        self.assertEqual(info["bearing_nodes_head"], 4)
        self.assertEqual(len(mesh.node_sets["BEAR_TOP"]), 4)
        self.assertIn(self.fasteners.CONTROL_NODE, nodes)

    def test_beam_mode_without_bearing_nodes_is_f003(self):
        mesh = stacked_plates()
        bolt = self.fasteners.normalize(entry(position=[50, 50, 2]))
        with self.assertRaises(ValueError) as raised:
            self.worker._build_job_bolt(mesh, bolt, [])
        self.assertIn("F003", str(raised.exception))

    def test_unknown_bearing_part_is_f002(self):
        bolt = self.fasteners.normalize(entry(bearing_parts=["Nope"]))
        with self.assertRaises(ValueError) as raised:
            self.worker._build_job_bolt(stacked_plates(), bolt, [])
        self.assertIn("F002", str(raised.exception))

    def solid_bolt(self, **changes):
        row = dict(mode="solid", part="Bolt", axis=[0, 0, 1], position=[0, 0, 0],
                   bearing_parts=None)
        row.update(changes)
        return self.fasteners.normalize(entry(**row))

    def test_solid_mode_cuts_at_mid_grip_not_mid_body(self):
        """T-257: the bolt body spans z 0..5, the clamped part z 1..3 (grip 2); the default
        cut is the middle of the GRIP (z 2.0), not the middle of the whole body (z 2.5)."""
        mesh, ids = clamped_bolt()
        pretensions, surfaces, beam, nodes, info, split = self.worker._build_job_bolt(
            mesh, self.solid_bolt(), [self.part("Bolt"), self.part("Clamp")])
        self.assertIsNone(beam)
        self.assertEqual((pretensions, surfaces), ([], []))
        self.assertAlmostEqual(info["t_cut_mm"], 2.0)
        self.assertAlmostEqual(info["grip_length_mm"], 2.0)
        self.assertEqual((info["t_head_mm"], info["t_nut_mm"]), (1.0, 3.0))
        self.assertEqual((info["elements_below"], info["elements_above"]), (12, 18))
        self.assertEqual(info["cut_pairs"], 4)
        self.assertEqual(split["set_b"], "BOLT_CUT_B")
        self.assertEqual(nodes[self.fasteners.CONTROL_NODE], (0.0, 0.0, 2.0))

    def test_solid_mode_cut_at_is_a_fraction_of_the_grip(self):
        mesh, ids = clamped_bolt()
        info = self.worker._build_job_bolt(mesh, self.solid_bolt(cut_at=0.25),
                                           [self.part("Bolt")])[4]
        self.assertAlmostEqual(info["t_cut_mm"], 1.0 + 0.25 * 2.0)

    def test_solid_mode_cut_outside_the_grip_is_f004(self):
        """The cut plane must lie strictly between the bearing planes, never in the head,
        the nut or on a bearing face."""
        for cut_at in (0.0, 1.0, -0.2, 1.5):
            mesh, ids = clamped_bolt()
            with self.assertRaises(ValueError) as raised:
                self.worker._build_job_bolt(mesh, self.solid_bolt(cut_at=cut_at),
                                            [self.part("Bolt")])
            self.assertIn("F004", str(raised.exception), cut_at)
            self.assertIn("bearing planes", str(raised.exception))

    def test_solid_mode_explicit_bearing_planes_move_the_default_cut(self):
        mesh, ids = clamped_bolt()
        info = self.worker._build_job_bolt(
            mesh, self.solid_bolt(bearing_planes=[1.0, 3.0], bearing_parts=["Clamp"]),
            [self.part("Bolt")])[4]
        self.assertAlmostEqual(info["t_cut_mm"], 2.0)

    def test_solid_mode_without_clamped_parts_is_f003(self):
        mesh, ids = tet_column(3)
        mesh.add_element_set("Bolt", ids)
        with self.assertRaises(ValueError) as raised:
            self.worker._build_job_bolt(mesh, self.solid_bolt(), [self.part("Bolt")])
        self.assertIn("F003", str(raised.exception))

    def test_solid_mode_hex_bolt_body_is_refused(self):
        mesh, ids = clamped_bolt()
        for eid in ids[:1]:
            element = mesh.elements[eid]
            mesh.elements[eid] = deck.Element(eid, "C3D8", tuple(element.nodes) * 2)
        with self.assertRaises(self.fasteners.FastenerError) as raised:
            self.worker._build_job_bolt(mesh, self.solid_bolt(), [self.part("Bolt")])
        self.assertIn("C3D8", str(raised.exception))

    def test_solid_mode_without_body_elements_is_f002(self):
        mesh, _ = column(2)
        bolt = self.fasteners.normalize(entry(mode="solid", part="Bolt", axis=[0, 0, 1],
                                              position=[0, 0, 0]))
        with self.assertRaises(ValueError) as raised:
            self.worker._build_job_bolt(mesh, bolt, [])
        self.assertIn("F002", str(raised.exception))

    def dat(self, name, first, second):
        text = ("total force (fx,fy,fz) for set %s and time  0.1000000E+01\n\n  %s\n\n"
                "total force (fx,fy,fz) for set %s and time  0.2000000E+01\n\n  %s\n"
                % (name, "%.6E %.6E %.6E" % first, name, "%.6E %.6E %.6E" % second))
        return {"text": text}

    def info(self):
        return {"preload_N": PRELOAD, "mode": "solid"}

    def test_bolt_results_solid_is_tension_positive(self):
        """The reaction on the cut copies above the cut projects on the axis as -F for a
        tensioned shank (measured: evidence/T-255 job.dat, axis -z, fz = +20200)."""
        split = {"axis": [0, 0, 1], "set_b": "BOLT_CUT_B"}
        out = self.worker._bolt_results(self.info(), self.dat("BOLT_CUT_B", (0, 0, -20250.0),
                                                              (0, 0, -20300.0)), None, split)
        self.assertAlmostEqual(out["force_N"], 20250.0)
        self.assertAlmostEqual(out["force_final_N"], 20300.0)
        self.assertAlmostEqual(out["relative_error"], 50.0 / PRELOAD)
        self.assertAlmostEqual(out["relative_change_final"], 100.0 / PRELOAD)
        flipped = {"axis": [0, 0, -1], "set_b": "BOLT_CUT_B"}      # axis reversed: same physics
        again = self.worker._bolt_results(self.info(), self.dat("BOLT_CUT_B", (0, 0, 20250.0),
                                                                (0, 0, 20300.0)), None, flipped)
        self.assertAlmostEqual(again["force_N"], 20250.0)

    def test_bolt_results_beam_is_tension_positive(self):
        beam = {"axis": [0, 0, -1], "set_top": "BEAR_TOP"}
        # measured: evidence/T-255 g/run-beam job.dat, axis -z, BEAR_TOP fz = +20200
        out = self.worker._bolt_results(self.info(), self.dat("BEAR_TOP", (0, 0, 20200.0),
                                                              (0, 0, 20200.0)), beam)
        self.assertAlmostEqual(out["force_N"], 20200.0)
        self.assertEqual(out["relative_error"], 0.0)

    def test_bolt_results_a_sign_flip_is_not_hidden(self):
        """T-257: no abs(): a compressive bolt force is negative and fails the 5 % gate."""
        beam = {"axis": [0, 0, -1], "set_top": "BEAR_TOP"}
        out = self.worker._bolt_results(self.info(), self.dat("BEAR_TOP", (0, 0, -20200.0),
                                                              (0, 0, -20200.0)), beam)
        self.assertLess(out["force_N"], 0.0)
        self.assertAlmostEqual(out["relative_error"], 2.0)
        split = {"axis": [0, 0, 1], "set_b": "BOLT_CUT_B"}
        out = self.worker._bolt_results(self.info(), self.dat("BOLT_CUT_B", (0, 0, 20200.0),
                                                              (0, 0, 20200.0)), None, split)
        self.assertLess(out["force_N"], 0.0)
        self.assertGreater(out["relative_error"], 0.05)

    def test_bolt_results_without_a_print_is_zero_force(self):
        split = {"axis": [0, 0, 1], "set_b": "BOLT_CUT_B"}
        out = self.worker._bolt_results(self.info(), {"text": ""}, None, split)
        self.assertEqual(out["force_N"], 0.0)
        self.assertEqual(out["relative_error"], 1.0)


class TestExtract(unittest.TestCase):
    DECK = ("*NODE\n1, 0, 0, 0\n2, 1, 0, 0\n3, 0, 1, 0\n"
            "*NSET, NSET=BEAR_TOP\n1, 2\n*NSET, NSET=BEAR_BOT\n3\n")

    def test_bearing_sets_are_load_zones(self):
        parsed = extract.parse_deck(self.DECK)
        self.assertEqual(parsed["bearing"], {1, 2, 3})
        self.assertTrue({1, 2, 3} <= parsed["cload"])

    def test_deck_without_a_beam_bolt_has_no_bearing_zone(self):
        parsed = extract.parse_deck("*NODE\n1, 0, 0, 0\n")
        self.assertEqual(parsed["bearing"], set())

    def test_total_force_history_is_in_print_order(self):
        text = ("total force (fx,fy,fz) for set S and time  0.1\n\n 1.0 2.0 3.0\n\n"
                "total force (fx,fy,fz) for set OTHER and time  0.1\n\n 9.0 9.0 9.0\n\n"
                "total force (fx,fy,fz) for set S and time  0.2\n\n 4.0 5.0 6.0\n")
        history = extract.total_force_history({"text": text}, "S")
        self.assertEqual(history, [(1.0, 2.0, 3.0), (4.0, 5.0, 6.0)])
        self.assertEqual(extract.total_force({"text": text}, "S"), history[-1])
        self.assertEqual(extract.total_force_history({}, "S"), [])

    def test_stress_location_names_the_bolt_bearing(self):
        self.assertIn("bolt bearing", extract.LOCATION_TEXT)


def study_error():
    """StudyError of the OptiFEM.core.study module the CLI resolves at call time (other tests
    purge and re-import OptiFEM modules, so the class imported at the top can be stale)."""
    return importlib.import_module("OptiFEM.core.study").StudyError


class TestCli(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from OptiFEM.cli import run_study
        cls.run_study = run_study

    def write(self, bolts):
        tmp = tempfile.mkdtemp(prefix="t255-cli-")
        path = Path(tmp) / "study.json"
        data = study_mod.empty_study("t", "m.FCStd")
        data["bolts"] = bolts
        path.write_text(json.dumps(data))
        return path

    def test_cli_does_not_monkeypatch_the_runner(self):
        """T-257: the study -> job wiring lives in runner._job_from; no import-time patch."""
        self.assertFalse(hasattr(fasteners, "install"))
        self.assertFalse(hasattr(fasteners, "uninstall"))
        self.assertFalse(getattr(self.run_study.runner.study_to_job, "_optifem_fasteners", False))
        self.assertFalse(hasattr(self.run_study.runner.study_to_job, "__wrapped__"))

    def test_study_load_accepts_a_good_bolt_and_legacy_rows(self):
        path = self.write([entry(), {"part": "Old", "preload_N": 1.0}])
        data = self.run_study._study_load(path)
        self.assertEqual(fasteners.active_bolts(data)[0]["preload_N"], PRELOAD)

    def test_study_load_refuses_a_bad_bolt_before_any_solve(self):
        path = self.write([entry(preload_N=None)])
        with self.assertRaises(study_error()) as raised:
            self.run_study._study_load(path)
        self.assertIn("F001", str(raised.exception))

    def test_study_load_refuses_two_bolts(self):
        path = self.write([entry(), entry(name="B2")])
        with self.assertRaises(study_error()):
            self.run_study._study_load(path)

    def test_study_json_roundtrip_keeps_the_bolt_block(self):
        path = self.write([entry(torque_Nm=40.4, preload_N=None)])
        data = study_mod.load(path)
        bolt = fasteners.active_bolts(data)[0]
        self.assertEqual(bolt["mode"], "beam")
        self.assertAlmostEqual(bolt["preload_N"], 40.4 * 1000.0 / 2.0)


if __name__ == "__main__":
    unittest.main()
