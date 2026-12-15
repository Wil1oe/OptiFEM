"""T-250 (G-140): tie edges of a hole bore (a cylindrical tie surface lying
inside the part, e.g. a sleeve tied in a plate's bolt hole) are 'hole rim'
zones with d = 2 x the local element size and no wall-thickness floor; the
other tie edges keep the T-247 rule. Hermetic: synthetic polar tet meshes."""

import importlib.util
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MOD = ROOT / "Mod"
for _path in (str(ROOT), str(MOD)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import numpy as np  # noqa: E402

from OptiFEM.core import extract  # noqa: E402
from OptiFEM.core import stress_measure as sm  # noqa: E402

KUHN = ((0, 1, 3, 7), (0, 3, 2, 7), (0, 2, 6, 7), (0, 6, 4, 7), (0, 4, 5, 7),
        (0, 5, 1, 7))
FACES = (("S1", (0, 1, 2)), ("S2", (0, 3, 1)), ("S3", (1, 3, 2)), ("S4", (2, 3, 0)))


class Ring(object):
    """A tet mesh of the annulus r0..r1 (nr cells), full circle (nt cells),
    z0..z1 (nz cells): structured in (r, theta, z), each cell split into 6
    tets."""

    def __init__(self, name, r0, r1, nr, nt, z0, z1, nz, first_node, first_element):
        self.name = name
        self.nodes, self.elements, index = {}, {}, {}
        nid = first_node
        for k in range(nz + 1):
            for j in range(nt):
                for i in range(nr + 1):
                    r = r0 + (r1 - r0) * i / nr
                    t = 2 * math.pi * j / nt
                    z = z0 + (z1 - z0) * k / nz
                    index[(i, j, k)] = nid
                    self.nodes[nid] = (r * math.cos(t), r * math.sin(t), z)
                    nid += 1
        eid = first_element
        for k in range(nz):
            for j in range(nt):
                for i in range(nr):
                    corner = [index[(i + (c & 1), (j + ((c >> 1) & 1)) % nt,
                                     k + ((c >> 2) & 1))] for c in range(8)]
                    for tet in KUHN:
                        self.elements[eid] = tuple(corner[c] for c in tet)
                        eid += 1
        self.next_node, self.next_element = nid, eid

    def faces_where(self, test):
        out = []
        for eid, element in self.elements.items():
            for name, corners in FACES:
                if all(test(self.nodes[element[c]]) for c in corners):
                    out.append((eid, name))
        return out

    def nodes_where(self, test):
        return sorted(nid for nid, xyz in self.nodes.items() if test(xyz))


def radius(p):
    return math.hypot(p[0], p[1])


def model(plate_outer=12.0, field=None, nt=24, with_text=False):
    """Plate: annulus r 3..plate_outer, z 0..8 (the hole r = 3). Sleeve:
    tube r 2..3, z -1..9 (sticks out both sides). The sleeve's outer face
    (master) is tied to the plate's bore (slave nodes) over the plate
    thickness: the plate's tie region is its whole bore, whose boundary is
    the two hole rims at z = 0 and z = 8. The plate is fixed at its outer
    rim; the sleeve carries the load at its top."""
    plate = Ring("Plate", 3.0, plate_outer, 6, nt, 0.0, 8.0, 16, 1, 1)
    sleeve = Ring("Sleeve", 2.0, 3.0, 2, nt, -1.0, 9.0, 20, plate.next_node,
                  plate.next_element)
    eps = 1e-6
    master = sleeve.faces_where(lambda p: abs(radius(p) - 3.0) < eps
                                and -eps <= p[2] <= 8.0 + eps)
    slave = plate.nodes_where(lambda p: abs(radius(p) - 3.0) < eps)
    fixed = plate.nodes_where(lambda p: abs(radius(p) - plate_outer) < eps)
    loaded = sleeve.nodes_where(lambda p: abs(p[2] - 9.0) < eps)
    lines = ["*HEADING", "synthetic plate with a tied sleeve", "*NODE"]
    for ring in (plate, sleeve):
        for nid, xyz in sorted(ring.nodes.items()):
            lines.append("%d, %.12g, %.12g, %.12g" % ((nid,) + xyz))
    lines.append("*ELEMENT, TYPE=C3D4, ELSET=EALL")
    for ring in (plate, sleeve):
        for eid, element in sorted(ring.elements.items()):
            lines.append("%d, %s" % (eid, ", ".join(str(n) for n in element)))
    for ring in (plate, sleeve):
        lines.append("*ELSET, ELSET=%s" % ring.name)
        ids = sorted(ring.elements)
        for start in range(0, len(ids), 16):
            lines.append(", ".join(str(i) for i in ids[start:start + 16]))
    lines += ["*MATERIAL, NAME=Al", "*ELASTIC", "70000, 0.3",
              "*MATERIAL, NAME=Steel", "*ELASTIC", "200000, 0.3",
              "*SOLID SECTION, ELSET=Plate, MATERIAL=Al",
              "*SOLID SECTION, ELSET=Sleeve, MATERIAL=Steel",
              "*SURFACE, NAME=CT_1_MASTER, TYPE=ELEMENT"]
    lines += ["%d, %s" % item for item in master]
    lines.append("*NSET, NSET=CT_1_SLAVE_N")
    for start in range(0, len(slave), 16):
        lines.append(", ".join(str(i) for i in slave[start:start + 16]))
    lines += ["*SURFACE, NAME=CT_1_SLAVE, TYPE=NODE", "CT_1_SLAVE_N",
              "*TIE, NAME=CT_1, POSITION TOLERANCE=0.1, ADJUST=NO",
              "CT_1_SLAVE, CT_1_MASTER", "*STEP", "*STATIC", "*BOUNDARY"]
    lines += ["%d, 1, 3, 0" % nid for nid in fixed]
    lines.append("*CLOAD")
    lines += ["%d, 3, -1.0" % nid for nid in loaded]
    lines.append("*END STEP")
    nodes = dict(plate.nodes)
    nodes.update(sleeve.nodes)
    field = field or (lambda p: 10.0)
    stress = {nid: [field(xyz), 0.0, 0.0, 0.0, 0.0, 0.0] for nid, xyz in nodes.items()}
    text = chr(10).join(lines) + chr(10)
    if with_text:
        return extract.parse_deck(text), stress, text
    return extract.parse_deck(text), stress


class TestBorePatch(unittest.TestCase):
    def cylinder(self, concave=True, arc=2 * math.pi, n=24, r=3.0):
        normals, centroids = [], []
        for j in range(n):
            t = arc * (j + 0.5) / n
            radial = np.array([math.cos(t), math.sin(t), 0.0])
            for z in (0.5, 1.5):
                centroids.append(r * radial + np.array([0.0, 0.0, z]))
                normals.append(-radial if concave else radial)
        return np.array(normals), np.ones(len(normals)), np.array(centroids)

    def test_concave_cylinder_is_a_bore(self):
        info = sm.bore_patch(*self.cylinder())
        self.assertTrue(info["bore"])
        self.assertAlmostEqual(info["radius_mm"], 3.0, places=3)
        self.assertAlmostEqual(abs(info["axis"][2]), 1.0, places=6)

    def test_convex_cylinder_and_plane_are_not(self):
        self.assertFalse(sm.bore_patch(*self.cylinder(concave=False))["bore"])
        normals = np.tile([0.0, 0.0, 1.0], (8, 1))
        centroids = np.array([[i, j, 0.0] for i in range(4) for j in range(2)], float)
        self.assertFalse(sm.bore_patch(normals, np.ones(8), centroids)["bore"])

    def test_a_partial_arc_still_counts(self):
        self.assertTrue(sm.bore_patch(*self.cylinder(arc=math.pi / 2))["bore"])

    def test_a_tube_bore_is_not_a_hole(self):
        normals, areas, centroids = self.cylinder(r=30.0)
        wall = np.array([[32.0 * math.cos(t), 32.0 * math.sin(t), z]
                         for t in np.linspace(0, 6, 12) for z in (0.5, 1.5)])
        info = sm.bore_patch(normals, areas, centroids, part_points=wall)
        self.assertTrue(info["cylinder"])
        self.assertFalse(info["bore"])
        plate = np.array([[x, y, z] for x in (-40, 40) for y in (-40, 40) for z in (0.5, 1.5)],
                         float)
        self.assertTrue(sm.bore_patch(*self.cylinder(), part_points=plate)["bore"])


class TestHoleRimZones(unittest.TestCase):
    def test_plate_hole_rims_and_sleeve_tie_edges(self):
        deck, stress = model()
        out = sm.compute(deck, stress, d=sm.AUTO, keep_zones=True)
        self.assertEqual(out["version"], sm.CHECK_VERSION)
        plate = out["parts"]["Plate"]
        rims = [zone for zone in plate["zones"] if zone["kind"] == sm.HOLE_RIM]
        self.assertEqual(len(rims), 2)               # z = 0 and z = 8
        for zone in rims:
            # d = 2 x local edge, no wall-thickness floor
            self.assertAlmostEqual(zone["d_mm"], 2.0 * zone["local_edge_mm"], places=4)
            self.assertLess(zone["d_mm"], plate["thickness_mm"])
            self.assertAlmostEqual(zone["bore_radius_mm"], 3.0, delta=0.05)
        self.assertEqual(plate["hole_rims"], 2)
        sleeve = out["parts"]["Sleeve"]
        kinds = {zone["kind"] for zone in sleeve["zones"]}
        self.assertNotIn(sm.HOLE_RIM, kinds)
        for zone in sleeve["zones"]:
            if zone["kind"] == "tie edge":
                self.assertAlmostEqual(zone["d_mm"], max(2.0 * zone["local_edge_mm"],
                                                         sleeve["thickness_mm"]), places=4)

    def test_old_rule_would_floor_d(self):
        deck, stress = model()
        out = sm.compute(deck, stress, d=sm.AUTO)
        plate = out["parts"]["Plate"]
        rim = next(zone for zone in plate["zones"] if zone["kind"] == sm.HOLE_RIM)
        # the floor the T-247 rule applied (the plate's 2V/S) is larger here
        self.assertGreater(max(2 * rim["local_edge_mm"], plate["thickness_mm"]), rim["d_mm"])

    def test_hole_rim_value_is_judged_beyond_d(self):
        def field(p):
            # a concentration around the hole decaying with distance
            if radius(p) < 3.0 - 1e-6:
                return 5.0                       # the sleeve
            return 10.0 + 40.0 / (1.0 + 2.0 * (radius(p) - 3.0))
        deck, stress = model(field=field)
        out = sm.compute(deck, stress, d=sm.AUTO)
        plate = out["parts"]["Plate"]
        self.assertIsNotNone(plate["hole_rim_mpa"])
        self.assertAlmostEqual(plate["hole_rim_mpa"], plate["m1_mpa"], places=6)
        self.assertEqual(plate["m1_location"]["nearest_zone"], sm.HOLE_RIM)
        compact = sm.compact(out)
        self.assertIn("hole_rim_mpa", compact["parts"]["Plate"])
        self.assertIn("hole_rim_location", compact["parts"]["Plate"])

    def test_a_tube_round_a_pin_is_not_a_hole(self):
        # plate annulus 3..4: the 'bore' is the tube's own bore (radius 3 >
        # half the part's extent 4): T-247 tie edges, with the floor
        deck, stress = model(plate_outer=4.0)
        out = sm.compute(deck, stress, d=sm.AUTO)
        kinds = {zone["kind"] for zone in out["parts"]["Plate"]["zones"]}
        self.assertNotIn(sm.HOLE_RIM, kinds)

    def test_reference_d_for_rims_from_an_old_reference(self):
        deck, stress = model()
        new = sm.compact(sm.compute(deck, stress, d=sm.AUTO))
        old = json.loads(json.dumps(new))
        old["version"] = 1
        for zone in old["parts"]["Plate"]["zones"]:
            if zone["kind"] == sm.HOLE_RIM:
                zone["kind"] = "tie edge"
                zone["d_mm"] = 99.0      # the floored d of the T-247 rule
        held = sm.compute(deck, stress, d=sm.AUTO, d_ref=old)
        for zone in held["parts"]["Plate"]["zones"]:
            if zone["kind"] == sm.HOLE_RIM:
                self.assertEqual(zone["d_source"], "reference")
                self.assertAlmostEqual(zone["d_mm"], 2 * zone["local_edge_mm"], places=4)
        same = sm.compute(deck, stress, d=sm.AUTO, d_ref=new)
        self.assertEqual([z["d_mm"] for z in same["parts"]["Plate"]["zones"]],
                         [z["d_mm"] for z in new["parts"]["Plate"]["zones"]])

    def test_is_current(self):
        self.assertTrue(sm.is_current({"version": sm.CHECK_VERSION}))
        self.assertFalse(sm.is_current({"version": 1}))
        self.assertFalse(sm.is_current(None))
        # the scoring signature version is unchanged (rows stay reusable)
        self.assertEqual(sm.VERSION, 1)


class TestRescoreOldChecks(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("run_study_t250_rims",
                                                      ROOT / "run_study.py")
        self.run_study = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.run_study)
        self.tmp = Path(tempfile.mkdtemp(prefix="t250-rims-"))
        self.run_study._SCORING.update({"measure": {"kind": sm.KIND_M1, "d": sm.AUTO,
                                                    "p": sm.DEFAULT_P}})

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, with_raw):
        run = self.tmp / ("raw" if with_raw else "noraw") / "run"
        run.mkdir(parents=True)
        old = {"version": 1, "d": sm.AUTO, "p": sm.DEFAULT_P, "parts": {},
               "warnings": [], "measure": {"kind": sm.KIND_M1, "d": sm.AUTO,
                                           "p": sm.DEFAULT_P}}
        (run / "result.json").write_text(json.dumps(
            {"status": "ok", "results": {"stress_check": old}}))
        if with_raw:
            from tests.unit.test_stress_measure import frd_text
            deck_text = model_text()
            (run / "job.inp").write_text(deck_text[0])
            (run / "job.frd").write_text(frd_text(deck_text[1]))
        return run / "result.json"

    def test_old_check_is_recomputed_where_the_raw_files_are(self):
        path = self.write(True)
        check, note = self.run_study._ensure_stress_check(path)
        self.assertIsNone(note)
        self.assertEqual(check["version"], sm.CHECK_VERSION)
        self.assertIn("Plate", check["parts"])

    def test_old_check_without_raw_files_is_kept_and_named(self):
        path = self.write(False)
        check, note = self.run_study._ensure_stress_check(path)
        self.assertIsNone(note)
        self.assertEqual(check["version"], 1)
        self.assertIn(sm.OLD_RULE_TEXT, check["warnings"])


def model_text():
    """(deck text, stress) of model() for files on disk."""
    _deck, stress, text = model(with_text=True)
    return text, stress


if __name__ == "__main__":
    unittest.main()
