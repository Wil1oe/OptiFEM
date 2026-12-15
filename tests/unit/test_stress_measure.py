"""T-247 (B-007): smoothed stress measures, per-part limits, scoring signature,
rescore. Hermetic: synthetic decks and nodal stress fields, no solver."""

import json
import math
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MOD = ROOT / "Mod"
for _path in (str(MOD), str(MOD / "OptiFEM")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from OptiFEM.core import convergence  # noqa: E402
from OptiFEM.core import extract  # noqa: E402
from OptiFEM.core import result_signature  # noqa: E402
from OptiFEM.core import stress_measure as sm  # noqa: E402
from OptiFEM.gui import constraints_panel  # noqa: E402

# Kuhn split of a cube into 6 conforming tets (cube corners 0..7, i + 2j + 4k).
KUHN = ((0, 1, 3, 7), (0, 3, 2, 7), (0, 2, 6, 7), (0, 6, 4, 7), (0, 4, 5, 7),
        (0, 5, 1, 7))
FACES = (("S1", (0, 1, 2)), ("S2", (0, 3, 1)), ("S3", (1, 3, 2)), ("S4", (2, 3, 0)))


class Block(object):
    """A structured tet block [x0,x1]x[y0,y1]x[z0,z1] with step h."""

    def __init__(self, name, lo, hi, h, first_node, first_element):
        self.name = name
        self.counts = [int(round((hi[i] - lo[i]) / h)) for i in range(3)]
        self.nodes, self.elements, self.index = {}, {}, {}
        nid = first_node
        for k in range(self.counts[2] + 1):
            for j in range(self.counts[1] + 1):
                for i in range(self.counts[0] + 1):
                    self.index[(i, j, k)] = nid
                    self.nodes[nid] = (lo[0] + i * h, lo[1] + j * h, lo[2] + k * h)
                    nid += 1
        eid = first_element
        for k in range(self.counts[2]):
            for j in range(self.counts[1]):
                for i in range(self.counts[0]):
                    corner = [self.index[(i + (c & 1), j + ((c >> 1) & 1), k + ((c >> 2) & 1))]
                              for c in range(8)]
                    for tet in KUHN:
                        self.elements[eid] = tuple(corner[c] for c in tet)
                        eid += 1
        self.next_node, self.next_element = nid, eid

    def faces_where(self, test):
        """[(eid, 'Sx')] of element faces whose 3 corners all pass test(xyz)."""
        out = []
        for eid, element in self.elements.items():
            for name, corners in FACES:
                if all(test(self.nodes[element[c]]) for c in corners):
                    out.append((eid, name))
        return out

    def nodes_where(self, test):
        return sorted(nid for nid, xyz in self.nodes.items() if test(xyz))


def tied_model(h, field=None):
    """Block A [0,8]x[0,4]x[0,4] with plate B [0,4]x[0,4]x[4,5] tied on A's
    top: the tie ends on A's free top at x = 4 (a singular edge). A is fixed
    at x = 8, B carries the load on its top. Returns (deck text, stress)."""
    a = Block("Block_A", (0, 0, 0), (8, 4, 4), h, 1, 1)
    b = Block("Plate_B", (0, 0, 4), (4, 4, 5), h, a.next_node, a.next_element)
    eps = 1e-9
    master = a.faces_where(lambda p: abs(p[2] - 4) < eps and p[0] <= 4 + eps)
    slave = b.nodes_where(lambda p: abs(p[2] - 4) < eps)
    fixed = a.nodes_where(lambda p: abs(p[0] - 8) < eps)
    loaded = b.nodes_where(lambda p: abs(p[2] - 5) < eps)
    lines = ["*HEADING", "synthetic tied block", "*NODE"]
    for block in (a, b):
        for nid, xyz in sorted(block.nodes.items()):
            lines.append("%d, %.9g, %.9g, %.9g" % ((nid,) + xyz))
    lines.append("*ELEMENT, TYPE=C3D4, ELSET=EALL")
    for block in (a, b):
        for eid, element in sorted(block.elements.items()):
            lines.append("%d, %s" % (eid, ", ".join(str(n) for n in element)))
    for block in (a, b):
        lines.append("*ELSET, ELSET=%s" % block.name)
        ids = sorted(block.elements)
        for start in range(0, len(ids), 16):
            lines.append(", ".join(str(i) for i in ids[start:start + 16]))
    lines += ["*MATERIAL, NAME=Steel", "*ELASTIC", "200000, 0.3",
              "*MATERIAL, NAME=Wood", "*ELASTIC", "10000, 0.3",
              "*SOLID SECTION, ELSET=Block_A, MATERIAL=Steel",
              "*SOLID SECTION, ELSET=Plate_B, MATERIAL=Wood",
              "*SURFACE, NAME=CT_1_MASTER, TYPE=ELEMENT"]
    lines += ["%d, %s" % item for item in master]
    lines.append("*NSET, NSET=CT_1_SLAVE_N")
    for start in range(0, len(slave), 16):
        lines.append(", ".join(str(i) for i in slave[start:start + 16]))
    lines += ["*SURFACE, NAME=CT_1_SLAVE, TYPE=NODE", "CT_1_SLAVE_N",
              "*TIE, NAME=CT_1, POSITION TOLERANCE=0.2, ADJUST=NO",
              "CT_1_SLAVE, CT_1_MASTER", "*STEP", "*STATIC", "*BOUNDARY"]
    lines += ["%d, 1, 3, 0" % nid for nid in fixed]
    lines.append("*CLOAD")
    lines += ["%d, 3, -1.0" % nid for nid in loaded]
    lines.append("*END STEP")
    nodes = dict(a.nodes)
    nodes.update(b.nodes)
    field = field or singular_field(h)
    stress = {nid: [field(xyz), 0.0, 0.0, 0.0, 0.0, 0.0] for nid, xyz in nodes.items()}
    return chr(10).join(lines) + chr(10), stress, {"a": a, "b": b, "fixed": fixed,
                                                   "loaded": loaded}


def singular_field(h):
    """sxx = 10 + 5 / sqrt(r + h/4), r = distance to the tie end line x = 4,
    z = 4: the nodal value AT the line grows as h shrinks (like a singular
    FE peak); away from it the field is smooth and mesh-independent."""
    def field(p):
        r = math.hypot(p[0] - 4.0, p[2] - 4.0)
        return 10.0 + 5.0 / math.sqrt(r + h / 4.0)
    return field


def frd_text(stress):
    lines = ["    1C", "    1UTEST", "    1PSTEP", "  100CL  101 1.0", " -4  STRESS      6    1",
             " -5  SXX         1    4    1    1", " -5  SYY         1    4    2    2",
             " -5  SZZ         1    4    3    3", " -5  SXY         1    4    1    2",
             " -5  SYZ         1    4    2    3", " -5  SZX         1    4    3    1"]
    for nid in sorted(stress):
        lines.append(" -1%10d%s" % (nid, "".join("%12.5E" % v for v in stress[nid])))
    lines += [" -3", "9999"]
    return chr(10).join(lines) + chr(10)


class TestDeckAndZones(unittest.TestCase):
    def setUp(self):
        text, stress, self.info = tied_model(1.0)
        self.deck = extract.parse_deck(text)
        self.stress = stress

    def test_parse_deck_reads_ties_and_node_surfaces(self):
        self.assertEqual(len(self.deck["ties"]), 1)
        tie = self.deck["ties"][0]
        self.assertEqual((tie["slave"], tie["master"]), ("CT_1_SLAVE", "CT_1_MASTER"))
        self.assertAlmostEqual(tie["tolerance"], 0.2)
        self.assertEqual(self.deck["node_surfaces"]["CT_1_SLAVE"], ["CT_1_SLAVE_N"])
        # the T-238 keys are unchanged
        for key in ("nodes", "elements", "elsets", "nsets", "surfaces", "contact_pairs",
                    "boundary", "cload", "sections"):
            self.assertIn(key, self.deck)

    def test_tie_boundary_edges_fixed_and_load_faces(self):
        full = sm.compute(self.deck, self.stress, d=1.5, keep_zones=True)
        zones_a = full["zones"]["Block_A"]["zones"]
        kinds = sorted(zone["kind"] for zone in zones_a)
        self.assertEqual(kinds, ["fixed", "tie edge"])
        tie = next(zone for zone in zones_a if zone["kind"] == "tie edge")
        ends = list(tie["a"]) + list(tie["b"])
        # the patch boundary: x = 0..4 on the top of A (z = 4); the free
        # continuation edge at x = 4 is in it
        self.assertTrue(all(abs(p[2] - 4.0) < 1e-9 and p[0] <= 4.0 + 1e-9 for p in ends))
        self.assertTrue(any(abs(p[0] - 4.0) < 1e-9 for p in ends))
        fixed = next(zone for zone in zones_a if zone["kind"] == "fixed")
        self.assertTrue(all(abs(p[0] - 8.0) < 1e-9 for p in fixed["tri"].reshape(-1, 3)))
        zones_b = full["zones"]["Plate_B"]["zones"]
        self.assertEqual(sorted(zone["kind"] for zone in zones_b), ["load", "tie edge"])
        load = next(zone for zone in zones_b if zone["kind"] == "load")
        self.assertTrue(all(abs(p[2] - 5.0) < 1e-9 for p in load["tri"].reshape(-1, 3)))

    def test_slave_faces_found_without_dropped_nodes(self):
        # drop a slave node (as the tie planner does for a node dependent
        # elsewhere): the slave region has no hole, B's zone stays one loop
        text, stress, _info = tied_model(1.0)
        deck = extract.parse_deck(text)
        deck["nsets"]["CT_1_SLAVE_N"] = deck["nsets"]["CT_1_SLAVE_N"][1:-3]
        full = sm.compute(deck, stress, d=1.5, keep_zones=True)
        ties = [zone for zone in full["zones"]["Plate_B"]["zones"]
                if zone["kind"] == "tie edge"]
        self.assertEqual(len(ties), 1)

    def test_bolt_hole_like_concentration_is_kept(self):
        # a hot spot far from every zone stays in M1
        def field(p):
            return 50.0 if (abs(p[0] - 7.0) < 1e-9 and abs(p[1] - 2.0) < 1e-9
                            and abs(p[2]) < 1e-9) else 1.0
        text, stress, _info = tied_model(1.0, field=field)
        out = sm.compute(extract.parse_deck(text), stress, d=0.5)
        self.assertAlmostEqual(out["parts"]["Block_A"]["m1_mpa"], 50.0)


class TestAutoD(unittest.TestCase):
    def test_d_auto_is_max_of_two_edges_and_thickness(self):
        text, stress, _info = tied_model(1.0)
        out = sm.compute(extract.parse_deck(text), stress, d=sm.AUTO)
        a = out["parts"]["Block_A"]
        # thickness 2V/S of an 8x4x4 block: 2*128/(2*(32+32+16)) = 1.6
        self.assertAlmostEqual(a["thickness_mm"], 1.6, places=6)
        for zone in a["zones"]:
            self.assertAlmostEqual(zone["d_mm"], max(2.0 * zone["local_edge_mm"], 1.6),
                                   places=4)
            self.assertEqual(zone["d_source"], "auto")
        # plate B 4x4x1: 2*16/(2*(16+4+4)) = 0.6667
        self.assertAlmostEqual(out["parts"]["Plate_B"]["thickness_mm"], 2.0 / 3.0, places=6)

    def test_fixed_d_and_reference_d(self):
        text, stress, _info = tied_model(1.0)
        deck = extract.parse_deck(text)
        fixed = sm.compute(deck, stress, d=2.5)
        self.assertTrue(all(z["d_mm"] == 2.5 and z["d_source"] == "set"
                            for z in fixed["parts"]["Block_A"]["zones"]))
        coarse = sm.compact(sm.compute(deck, stress, d=sm.AUTO))
        text2, stress2, _info2 = tied_model(0.5)
        fine = sm.compute(extract.parse_deck(text2), stress2, d=sm.AUTO, d_ref=coarse)
        self.assertTrue(fine["d_reference"])
        for zone in fine["parts"]["Block_A"]["zones"]:
            ref = next(z for z in coarse["parts"]["Block_A"]["zones"]
                       if z["kind"] == zone["kind"])
            self.assertEqual(zone["d_source"], "reference")
            self.assertAlmostEqual(zone["d_mm"], ref["d_mm"])

    def test_excluded_fraction_warning(self):
        text, stress, _info = tied_model(1.0)
        out = sm.compute(extract.parse_deck(text), stress, d=3.0)
        self.assertGreater(out["parts"]["Plate_B"]["excluded_fraction"], 0.30)
        self.assertTrue(any("Plate_B" in text for text in out["warnings"]))

    def test_fully_excluded_part_uses_m2_with_a_note(self):
        text, stress, _info = tied_model(1.0)
        out = sm.compute(extract.parse_deck(text), stress, d=50.0)
        row = out["parts"]["Plate_B"]
        self.assertIsNone(row["m1_mpa"])
        self.assertEqual(row["m1_status"], sm.FULLY_EXCLUDED)
        judged = sm.evaluate(out, {"kind": sm.KIND_M1}, {"kind": "single", "mpa": 100.0})
        self.assertEqual(judged["parts"]["Plate_B"]["measure"], sm.KIND_M2)
        self.assertIn("M2 used", judged["parts"]["Plate_B"]["note"])


class TestSingularRefinement(unittest.TestCase):
    """Raw grows on refinement at the tie edge, M1 (fixed d) converges."""

    def test_raw_grows_m1_converges(self):
        raw, m1 = [], []
        for h in (1.0, 0.5, 0.25):
            text, stress, _info = tied_model(h)
            out = sm.compute(extract.parse_deck(text), stress, d=1.5)
            raw.append(out["parts"]["Block_A"]["raw_mpa"])
            m1.append(out["parts"]["Block_A"]["m1_mpa"])
        self.assertLess(raw[0], raw[1])
        self.assertLess(raw[1], raw[2])
        self.assertGreater((raw[2] - raw[0]) / raw[2], 0.15)
        self.assertLess(abs(m1[2] - m1[1]) / m1[2], 0.02)
        raw_q = convergence.assess({"key": "raw", "label": "raw", "sense": "max"},
                                   raw, [1.0, 0.5, 0.25], 1)
        self.assertEqual(raw_q["status"], "singular")
        m1_q = convergence.assess({"key": "m1", "label": "m1", "sense": "max",
                                   "measure": sm.KIND_M1}, m1, [1.0, 0.5, 0.25], 1)
        self.assertEqual(m1_q["status"], "converged")


class TestPercentile(unittest.TestCase):
    def test_weighted_percentile(self):
        # equal weights: plain midpoint interpolation
        self.assertAlmostEqual(sm.weighted_percentile([1, 2, 3, 4], [1, 1, 1, 1], 50), 2.5)
        # a heavy low value pulls the percentile down
        self.assertLess(sm.weighted_percentile([1, 2, 3, 4], [10, 1, 1, 1], 50), 1.5)
        self.assertAlmostEqual(sm.weighted_percentile([5.0], [2.0], 99.5), 5.0)
        self.assertIsNone(sm.weighted_percentile([], [], 50))

    def test_m2_uses_element_volume_shares(self):
        text, stress, _info = tied_model(1.0)
        deck = extract.parse_deck(text)
        out = sm.compute(deck, stress, d=1.5, p=99.5)
        a = out["parts"]["Block_A"]
        self.assertLessEqual(a["m2_mpa"], a["raw_mpa"])
        self.assertGreater(a["m2_mpa"], 10.0)
        p90 = sm.compute(deck, stress, d=1.5, p=90.0)["parts"]["Block_A"]["m2_mpa"]
        self.assertLess(p90, a["raw_mpa"])
        lower = sm.compute(deck, stress, d=1.5, p=50.0)["parts"]["Block_A"]["m2_mpa"]
        self.assertLess(lower, a["m2_mpa"])


class TestSpecsAndLimits(unittest.TestCase):
    def test_measure_and_limit_specs(self):
        self.assertEqual(sm.measure_spec({})["kind"], sm.KIND_RAW)
        study = {"optimization": {"stress_measure": {"kind": "peak_away_from_edges",
                                                     "d": "auto"},
                                  "stress_limit": {"kind": "per_part_fos", "fos": 2.0},
                                  "limits": {"max_stress_mpa": 100.0}}}
        self.assertEqual(sm.measure_spec(study), {"kind": sm.KIND_M1, "d": "auto",
                                                  "p": 99.5})
        self.assertEqual(sm.limit_spec(study), {"kind": sm.LIMIT_FOS, "fos": 2.0})
        self.assertEqual(sm.limit_spec({"optimization": {"limits": {"max_stress_mpa": 30}}}),
                         {"kind": sm.LIMIT_SINGLE, "mpa": 30.0})
        self.assertFalse(sm.is_default(study))
        self.assertTrue(sm.is_default({"optimization": {"limits": {"max_stress_mpa": 30}}}))
        with self.assertRaises(ValueError):
            sm.measure_spec({"optimization": {"stress_measure": {"kind": "gauge"}}})
        with self.assertRaises(ValueError):
            sm.measure_spec({"optimization": {"stress_measure": {
                "kind": "peak_away_from_edges", "d": -1}}})

    def test_per_part_fos_limits_from_the_materials_table(self):
        from OptiFEM.core import materials
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "materials.csv").write_text(
                "# optifem-units: stress=MPa density=kg/m3\n"
                "name,E,nu,density,yield\n"
                "Bamboo,10000,0.3,700,45\nAlu,69000,0.33,2700,276\n"
                "Steel,193000,0.3,8000,205\n",
                encoding="utf-8")
            study = {"materials_file": "materials.csv",
                     "parts": [{"name": "Tube", "material": "Bamboo"},
                               {"name": "Plate", "material": "Alu"},
                               {"name": "Sleeve", "material": "Steel"},
                               {"name": "Odd", "material": "Unknown"}]}
            yields = materials.part_yields(study, tmp)
        limits = sm.part_limits({"kind": sm.LIMIT_FOS, "fos": 2.0}, yields,
                                ["Tube", "Plate", "Sleeve", "Odd"])
        self.assertAlmostEqual(limits["Tube"][0], 22.5)
        self.assertAlmostEqual(limits["Plate"][0], 138.0)
        self.assertAlmostEqual(limits["Sleeve"][0], 102.5)
        self.assertIsNone(limits["Odd"][0])
        check = {"parts": {"Tube": {"m1_mpa": 27.0, "m2_mpa": 20.0, "raw_mpa": 60.0},
                           "Plate": {"m1_mpa": 35.0, "m2_mpa": 30.0, "raw_mpa": 130.0},
                           "Sleeve": {"m1_mpa": 12.0, "m2_mpa": 10.0, "raw_mpa": 40.0},
                           "Odd": {"m1_mpa": 1.0, "m2_mpa": 1.0, "raw_mpa": 1.0}}}
        judged = sm.evaluate(check, {"kind": sm.KIND_M1}, {"kind": sm.LIMIT_FOS, "fos": 2.0},
                             yields)
        self.assertEqual(judged["governing"]["part"], "Tube")
        self.assertAlmostEqual(judged["utilisation"], 27.0 / 22.5)
        self.assertFalse(judged["feasible"])
        self.assertAlmostEqual(judged["parts"]["Plate"]["fos"], 276.0 / 35.0)
        self.assertEqual(judged["skipped"], ["Odd"])
        # the raw peak (130 MPa in the plate) does not decide anything
        raw = sm.evaluate(check, {"kind": sm.KIND_RAW}, {"kind": sm.LIMIT_FOS, "fos": 2.0},
                          yields)
        self.assertEqual(raw["governing"]["part"], "Tube")
        self.assertAlmostEqual(raw["utilisation"], 60.0 / 22.5)


class TestSignatureIsolation(unittest.TestCase):
    STUDY = {"name": "s", "mesh": {"size": 5.0, "order": 1}, "parts": [],
             "loads": [], "optimization": {"limits": {"max_stress_mpa": 30.0}}}

    def _info(self, study):
        return result_signature.for_study(study, None, mesh={"size": 5.0, "order": 1},
                                          job={"mesh": {"size": 5.0, "order": 1},
                                               "loads": []})

    def test_default_study_signature_unchanged(self):
        info = self._info(self.STUDY)
        self.assertNotIn("scoring", info["components"])
        legacy = {"version": result_signature.VERSION}
        legacy.update({key: info["components"].get(key)
                       for key in result_signature.COMPONENTS})
        self.assertEqual(info["signature"], result_signature.canonical(legacy))

    def test_scoring_changes_only_the_signature_not_the_solve_components(self):
        scored = json.loads(json.dumps(self.STUDY))
        scored["optimization"]["stress_measure"] = {"kind": "peak_away_from_edges",
                                                    "d": "auto"}
        scored["optimization"]["stress_limit"] = {"kind": "per_part_fos", "fos": 2.0}
        a, b = self._info(self.STUDY), self._info(scored)
        self.assertNotEqual(a["signature"], b["signature"])
        for key in result_signature.COMPONENTS:
            self.assertEqual(a["components"][key], b["components"][key])
        self.assertIn("scoring", b["components"])
        self.assertIn("stress scoring", result_signature.difference(a, b))
        # another d is another scoring
        other = json.loads(json.dumps(scored))
        other["optimization"]["stress_measure"]["d"] = 10.0
        self.assertNotEqual(self._info(other)["signature"], b["signature"])
        # the FOS value is applied when rows are judged: same signature
        fos3 = json.loads(json.dumps(scored))
        fos3["optimization"]["stress_limit"]["fos"] = 3.0
        self.assertEqual(self._info(fos3)["signature"], b["signature"])


class TestConvergenceSpecs(unittest.TestCase):
    def test_measure_specs_use_part_limits_and_drop_raw_overall(self):
        specs = convergence.quantity_specs(["A", "B"], measure=sm.KIND_M1)
        keys = [spec["key"] for spec in specs]
        self.assertNotIn("max_stress_mpa", keys)
        self.assertIn("max_stress_mpa:A", keys)
        spec = next(item for item in specs if item["key"] == "max_stress_mpa:A")
        self.assertEqual(spec["limit"], "stress_limit_mpa:A")
        self.assertTrue(spec["label"].startswith("M1"))
        legacy = convergence.quantity_specs(["A"])
        self.assertIn("max_stress_mpa", [item["key"] for item in legacy])
        self.assertEqual(next(item for item in legacy
                              if item["key"] == "max_stress_mpa:A")["limit"],
                         "max_stress_mpa")


class TestConstraintsHelpers(unittest.TestCase):
    def test_read_and_apply_scoring(self):
        self.assertEqual(constraints_panel.read_scoring({})["measure"], "raw")
        study = constraints_panel.apply_scoring({"optimization": {"limits": {
            "max_stress_mpa": 30.0}}}, "peak_away_from_edges", d_auto=False, d_mm=12.0,
            limit="per_part_fos", fos=2.0)
        self.assertEqual(study["optimization"]["stress_measure"],
                         {"kind": "peak_away_from_edges", "d": 12.0})
        self.assertEqual(study["optimization"]["stress_limit"],
                         {"kind": "per_part_fos", "fos": 2.0})
        self.assertEqual(study["optimization"]["limits"]["max_stress_mpa"], 30.0)
        values = constraints_panel.read_scoring(study)
        self.assertEqual((values["measure"], values["d_auto"], values["d_mm"],
                          values["limit"], values["fos"]),
                         ("peak_away_from_edges", False, 12.0, "per_part_fos", 2.0))
        raw = constraints_panel.apply_scoring(study, "raw", limit="single")
        self.assertEqual(raw["optimization"]["stress_measure"], {"kind": "raw"})
        self.assertTrue(sm.is_default(raw))
        with self.assertRaises(ValueError):
            constraints_panel.apply_scoring({}, "peak_away_from_edges", d_auto=False,
                                            d_mm=0.0)
        for key in dict(constraints_panel.MEASURE_ITEMS):
            self.assertTrue(constraints_panel.MEASURE_TIPS[key])
        self.assertIn("singular", constraints_panel.MEASURE_TIPS["peak_away_from_edges"])
        for _key, title in constraints_panel.MEASURE_ITEMS + constraints_panel.LIMIT_ITEMS:
            # T-234: at most 3 words; 'Peak away from edges' is the
            # packet's own item name
            self.assertLessEqual(len(title.split()), 4 if title.startswith("Peak") else 3)


def minimal_study(root, parts=(), optimization=None):
    """A study.json that core.study.load accepts."""
    return {"name": "t", "schema": "optifem/study/v1",
            "base_document": str(Path(root) / "model.FCStd"),
            "units": {"length": "mm", "force": "N", "stress": "MPa", "mass": "kg"},
            "loads": [], "bolts": [], "contacts": {"pairs": [], "overrides": []},
            "constraints": [], "objective": {}, "solver": {}, "output": {},
            "materials_file": "materials.csv", "parts": list(parts),
            "parameters": [{"id": "x", "type": "continuous", "min": 0, "max": 1,
                            "value": 0.5, "binding": {"kind": "spreadsheet",
                                                      "object": "P", "alias": "x"}}],
            "optimization": optimization or {}}


class TestRescore(unittest.TestCase):
    """--rescore: rows with job.inp/job.frd are rescored and re-signed; rows
    without them are 'needs re-solve'; nothing is defaulted."""

    def _store(self, root, rows):
        store = root / "doe"
        (store).mkdir(parents=True)
        connection = sqlite3.connect(str(store / "study.db"))
        connection.execute("CREATE TABLE runs (run_id INTEGER PRIMARY KEY, param_hash TEXT,"
                           " parameters TEXT, status TEXT, signature TEXT, variant TEXT,"
                           " worker TEXT, attempt INTEGER DEFAULT 0, failure_code TEXT,"
                           " result_path TEXT, wall_time REAL, created_at TEXT,"
                           " updated_at TEXT, started_at TEXT, finished_at TEXT)")
        for index, (digest, values, signature) in enumerate(rows, 1):
            connection.execute("INSERT INTO runs (run_id, param_hash, parameters, status,"
                               " signature) VALUES (?, ?, ?, 'done', ?)",
                               (index, digest, json.dumps(values), signature))
        connection.commit()
        connection.close()
        return store

    def test_rescore_paths(self):
        from OptiFEM.cli import run_study
        from OptiFEM.core import study_db
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "materials.csv").write_text(
                "# optifem-units: stress=MPa density=kg/m3\n"
                "name,E,nu,density,yield\nSteel,200000,0.3,7800,40\nWood,10000,0.3,700,40\n",
                encoding="utf-8")
            study = minimal_study(root, parts=[
                {"name": "Block_A", "material": "Steel"},
                {"name": "Plate_B", "material": "Wood"}], optimization={
                "limits": {"max_displacement_mm": 50.0, "max_stress_mpa": 100.0},
                "stress_measure": {"kind": "peak_away_from_edges", "d": 1.5},
                "stress_limit": {"kind": "per_part_fos", "fos": 2.0}})
            study_path = root / "study.json"
            study_path.write_text(json.dumps(study), encoding="utf-8")
            work = root / "work"
            here, away = {"x": 0.25}, {"x": 0.75}
            rows = []
            components = {"mesh": "m", "strategy": "s", "model": "mo", "inputs": "i"}
            old_signature = result_signature.signature_of(components)
            for values in (here, away):
                rows.append((study_db.canonical_hash(values), values, old_signature))
            store = self._store(work, rows)
            for digest, values, _sig in rows:
                run = store / "variants" / digest[:16] / "run"
                run.mkdir(parents=True)
                payload = {"status": "ok", "results": {
                    "max_stress_mpa": 99.0, "max_displacement_mm": 1.0, "mass_kg": 2.0},
                    "result_signature": {"signature": old_signature, "version": 1,
                                         "components": dict(components)}}
                (run / "result.json").write_text(json.dumps(payload), encoding="utf-8")
                if values is here:
                    text, stress, _info = tied_model(1.0)
                    (run / "job.inp").write_text(text, encoding="utf-8")
                    (run / "job.frd").write_text(frd_text(stress), encoding="utf-8")
            code = run_study.rescore_study(study_path, work)
            self.assertEqual(code, 0)
            report = json.loads((work / "rescore.json").read_text(encoding="utf-8"))
            self.assertEqual(report["counts"]["rescored"], 1)
            self.assertEqual(report["counts"]["needs_resolve"], 1)
            rescored = next(item for item in report["rows"] if item["status"] == "rescored")
            self.assertIn(rescored["governing_part"], ("Block_A", "Plate_B"))
            self.assertIsNotNone(rescored["stress_utilisation"])
            missing = next(item for item in report["rows"]
                           if item["status"] == "needs re-solve")
            self.assertIn("re-solve", missing["note"])
            # the rescored row carries the scoring signature everywhere
            digest = rows[0][0]
            result = json.loads((store / "variants" / digest[:16] / "run" /
                                 "result.json").read_text(encoding="utf-8"))
            self.assertIn("stress_check", result["results"])
            new_signature = result["result_signature"]["signature"]
            self.assertNotEqual(new_signature, old_signature)
            self.assertIn("scoring", result["result_signature"]["components"])
            for key in components:
                self.assertEqual(result["result_signature"]["components"][key],
                                 components[key])
            db = {row["param_hash"]: row for row in study_db.read_rows(store / "study.db")}
            self.assertEqual(db[digest]["signature"], new_signature)
            self.assertEqual(db[rows[1][0]]["signature"], old_signature)
            missing_result = json.loads((store / "variants" / rows[1][0][:16] / "run" /
                                         "result.json").read_text(encoding="utf-8"))
            self.assertNotIn("stress_check", missing_result["results"])

    def test_default_study_has_nothing_to_rescore(self):
        from OptiFEM.cli import run_study
        with tempfile.TemporaryDirectory() as tmp:
            study_path = Path(tmp) / "study.json"
            study_path.write_text(json.dumps(minimal_study(tmp, optimization={
                "limits": {"max_displacement_mm": 1.0, "max_stress_mpa": 1.0}})),
                encoding="utf-8")
            self.assertEqual(run_study.rescore_study(study_path, Path(tmp)), 0)
            self.assertFalse((Path(tmp) / "rescore.json").exists())


class TestDefaultScoringUnchanged(unittest.TestCase):
    def test_direct_candidates_rows_unchanged_for_default_studies(self):
        from OptiFEM.cli import run_study
        run_study._scoring_setup({"optimization": {"limits": {"max_stress_mpa": 50.0}}},
                                 Path("."), legacy_stress=50.0)
        self.assertFalse(run_study._scoring_on())
        saved = (run_study.STRESS_LIMIT_MPA, run_study.DISP_LIMIT_MM)
        try:
            run_study.STRESS_LIMIT_MPA, run_study.DISP_LIMIT_MM = 50.0, 2.0
            records = [{"ok": True, "values": {"x": 1.0}, "result": {"results": {
                "max_stress_mpa": 40.0, "max_displacement_mm": 1.0, "mass_kg": 3.0}}}]
            rows = run_study._direct_candidates(records, {})
            self.assertEqual(set(rows[0]), {"values", "mass_kg", "mass_source",
                                            "max_stress_mpa", "max_displacement_mm",
                                            "feasible"})
            self.assertTrue(rows[0]["feasible"])
            self.assertEqual(run_study._constraints_block(),
                             {"max_displacement_mm": 2.0, "max_stress_mpa": 50.0})
        finally:
            run_study.STRESS_LIMIT_MPA, run_study.DISP_LIMIT_MM = saved


if __name__ == "__main__":
    unittest.main()
