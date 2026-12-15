"""T-251 (G-016): orthotropic cards, admissibility, material axes.

CalculiX 2.21 reads *ELASTIC, TYPE=ENGINEERING CONSTANTS as eight constants
on line 1 and G23 + temperature on line 2; nine on one line segfaults and a
6 + 3 split is 'not enough' (exit 201). These tests pin the card text, the
refusals, the per-part *ORIENTATION and the cylinder-axis detection, and
that isotropic decks are byte-identical to the pre-T-251 writer (golden
decks in tests/fixtures/t251, written by the T-250 deck.py).
"""

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, materials, parts, runner, study as study_mod  # noqa: E402

GOLDEN = ROOT / "tests" / "fixtures" / "t251"
BAMBOO = {"E1": 12000.0, "E2": 1000.0, "E3": 1000.0, "nu12": 0.30, "nu13": 0.30,
          "nu23": 0.40, "G12": 800.0, "G13": 800.0, "G23": 300.0, "density": 6.3e-10}
STEEL = {"E": 210000.0, "nu": 0.3, "density": 7.85e-9}


def mesh_for(module=deck):
    nodes = {i: module.Node(i, float(x), float(y), float(z)) for i, (x, y, z) in enumerate(
        [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0, 0, 1), (1, 0, 1), (1, 1, 1),
         (0, 1, 1), (2, 0, 0), (2, 1, 0), (2, 0, 1), (2, 1, 1)], 1)}
    elements = {1: module.Element(1, "C3D8", (1, 2, 3, 4, 5, 6, 7, 8)),
                2: module.Element(2, "C3D8", (2, 9, 10, 3, 6, 11, 12, 7))}
    mesh = module.Mesh(nodes, elements)
    mesh.add_node_set("FIX", [1, 4, 5, 8])
    mesh.add_node_set("TIP", [9, 10, 11, 12])
    mesh.add_element_set("Left", [1])
    mesh.add_element_set("Right", [2])
    return mesh


def _steps():
    return [{"boundaries": [{"node_set": "FIX", "dof": ["ux", "uy", "uz"]}],
             "loads": [{"node_set": "TIP", "magnitude": 10.0, "direction": [0, 0, -1]}]}]


def iso_studies():
    """Isotropic decks pinned byte-for-byte against the T-250 writer."""
    return {
        "iso_single": {"title": "iso", "materials": {"Steel": dict(STEEL)}, "steps": _steps()},
        "iso_parts": {"title": "iso2",
                      "materials": {"Steel": dict(STEEL),
                                    "Alu": {"E": 68900.0, "nu": 0.33, "density": 2.7e-9,
                                            "thermal_expansion": 2.3e-5}},
                      "part_materials": {"Left": "Steel", "Right": "Alu"},
                      "steps": _steps()},
    }


def build(study_dict):
    return deck.build(study_dict, mesh=mesh_for())


class TestGoldenIsotropic(unittest.TestCase):
    def test_isotropic_decks_are_byte_identical_to_t250(self):
        for name, study_dict in iso_studies().items():
            with self.subTest(name=name):
                expected = (GOLDEN / ("%s.inp" % name)).read_text(encoding="utf-8")
                self.assertEqual(build(study_dict), expected)

    def test_orientation_on_isotropic_part_changes_nothing(self):
        study_dict = iso_studies()["iso_parts"]
        study_dict["part_orientations"] = {"Left": [0, 1, 0], "Right": [1, 1, 1]}
        expected = (GOLDEN / "iso_parts.inp").read_text(encoding="utf-8")
        self.assertEqual(build(study_dict), expected)


class TestEngineeringConstantsCard(unittest.TestCase):
    def test_golden_card_two_lines_with_temperature(self):
        self.assertEqual(deck.orthotropic_card("B", BAMBOO), [
            "*ELASTIC, TYPE=ENGINEERING CONSTANTS",
            "12000, 1000, 1000, 0.3, 0.3, 0.4, 800, 800",
            "300, 0"])

    def test_first_line_has_exactly_eight_values(self):
        card = deck.orthotropic_card("B", BAMBOO)
        self.assertEqual(len(card[1].split(",")), 8)
        self.assertEqual(len(card[2].split(",")), 2)

    def test_deck_block_order(self):
        text = build({"title": "o", "materials": {"Bamboo": dict(BAMBOO)},
                      "steps": _steps()})
        self.assertIn("*MATERIAL, NAME=Bamboo\n*ELASTIC, TYPE=ENGINEERING CONSTANTS\n"
                      "12000, 1000, 1000, 0.3, 0.3, 0.4, 800, 800\n300, 0\n"
                      "*DENSITY\n6.3e-10\n*SOLID SECTION, ELSET=EALL, MATERIAL=Bamboo\n",
                      text)
        self.assertNotIn("TYPE=ORTHO", text)

    def test_incomplete_set_is_refused(self):
        props = dict(BAMBOO)
        del props["G23"]
        with self.assertRaises(deck.DeckError) as caught:
            deck.orthotropic_card("B", props)
        self.assertIn("G23", str(caught.exception))


class TestAdmissibility(unittest.TestCase):
    def refused(self, **change):
        props = dict(BAMBOO, **change)
        problems = materials.orthotropic_problems(props)
        self.assertTrue(problems, change)
        with self.assertRaises(deck.DeckError) as caught:
            deck.orthotropic_card("Bad", props)
        self.assertIn("not physically admissible", str(caught.exception))
        self.assertIn("Bad", str(caught.exception))
        return " ".join(problems)

    def test_defaults_are_admissible(self):
        self.assertEqual(materials.orthotropic_problems(BAMBOO), [])

    def test_nonpositive_modulus(self):
        self.assertIn("E2 must be > 0", self.refused(E2=0.0))
        self.assertIn("G13 must be > 0", self.refused(G13=-5.0))

    def test_poisson_bound(self):
        # |nu21| < sqrt(E2/E1) is the same pair; nu12 = 4 > sqrt(12) = 3.46
        self.assertIn("nu12", self.refused(nu12=4.0))
        self.assertIn("nu23", self.refused(nu23=1.0))

    def test_not_positive_definite(self):
        text = self.refused(E1=1000.0, nu12=0.7, nu13=0.7, nu23=0.7)
        self.assertIn("positive definite", text)

    def test_csv_import_names_row_and_column(self):
        csv = ("# optifem-units: stress=MPa density=kg/m3\n"
               "name,density,E1,E2,E3,nu12,nu13,nu23,G12,G13,G23\n"
               "Bad,630,12000,1000,1000,0.3,0.3,1.2,800,800,300\n")
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_text(csv)
        self.assertEqual(caught.exception.row, 2)  # header = row 1
        self.assertIn("nu23", str(caught.exception))


class TestOrientationWriter(unittest.TestCase):
    def test_points_are_orthonormal(self):
        for direction in ([1, 0, 0], [0, 1, 0], [0, 0, 1], [1, 2, 2], [0.906, 0.423, 0.0]):
            a, b = deck.orientation_points(direction)
            self.assertAlmostEqual(math.sqrt(sum(v * v for v in a)), 1.0)
            self.assertAlmostEqual(math.sqrt(sum(v * v for v in b)), 1.0)
            self.assertAlmostEqual(sum(p * q for p, q in zip(a, b)), 0.0)

    def test_global_x_gives_identity(self):
        self.assertEqual(deck.orientation_points([2, 0, 0]),
                         ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0)))

    def test_axis_kind_card_per_part(self):
        text = build({"title": "o", "materials": {"Bamboo": dict(BAMBOO), "Steel": dict(STEEL)},
                      "part_materials": {"Left": "Bamboo", "Right": "Bamboo"},
                      "part_orientations": {"Left": [0, 0, 1], "Right": [1, 2, 2]},
                      "steps": _steps()})
        self.assertIn("*ORIENTATION, NAME=OR_Left, SYSTEM=RECTANGULAR\n0, 0, 1, 1, 0, 0\n", text)
        self.assertIn("*ORIENTATION, NAME=OR_Right, SYSTEM=RECTANGULAR\n"
                      "0.333333333333, 0.666666666667, 0.666666666667, "
                      "0.942809041582, -0.235702260396, -0.235702260396\n", text)
        self.assertIn("*SOLID SECTION, ELSET=Left, MATERIAL=Bamboo, ORIENTATION=OR_Left", text)
        self.assertIn("*SOLID SECTION, ELSET=Right, MATERIAL=Bamboo, ORIENTATION=OR_Right", text)
        # cards come before the sections that use them
        self.assertLess(text.index("*ORIENTATION, NAME=OR_Left"),
                        text.index("*SOLID SECTION, ELSET=Left"))

    def test_global_part_has_no_card(self):
        text = build({"title": "o", "materials": {"Bamboo": dict(BAMBOO)},
                      "part_materials": {"Left": "Bamboo", "Right": "Bamboo"},
                      "part_orientations": {"Left": None, "Right": [0, 1, 0]},
                      "steps": _steps()})
        self.assertNotIn("OR_Left", text)
        self.assertIn("*SOLID SECTION, ELSET=Left, MATERIAL=Bamboo\n", text)
        self.assertIn("ORIENTATION=OR_Right", text)

    def test_single_eall_orientation(self):
        text = build({"title": "o", "materials": {"Bamboo": dict(BAMBOO)},
                      "part_orientations": {"EALL": [0, 1, 0]}, "steps": _steps()})
        self.assertIn("*ORIENTATION, NAME=OR_EALL, SYSTEM=RECTANGULAR\n0, 1, 0, 1, 0, 0\n", text)
        self.assertIn("*SOLID SECTION, ELSET=EALL, MATERIAL=Bamboo, ORIENTATION=OR_EALL", text)

    def test_zero_direction_is_refused(self):
        with self.assertRaises(deck.DeckError):
            build({"title": "o", "materials": {"Bamboo": dict(BAMBOO)},
                   "part_materials": {"Left": "Bamboo", "Right": "Bamboo"},
                   "part_orientations": {"Left": [0, 0, 0]}, "steps": _steps()})


class TestMaterialAxisSchema(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(parts.normalize_material_axis(None), {"kind": "global"})
        self.assertEqual(parts.normalize_material_axis({"kind": "global"}), {"kind": "global"})
        self.assertEqual(parts.normalize_material_axis({"kind": "cylinder_axis"}),
                         {"kind": "cylinder_axis"})
        self.assertEqual(parts.normalize_material_axis({"kind": "cylindrical"}),
                         {"kind": "cylinder_axis"})
        self.assertEqual(parts.normalize_material_axis({"kind": "axis", "direction": [0, -2, 0]}),
                         {"kind": "axis", "direction": [0.0, 1.0, 0.0]})

    def test_errors_are_p014_and_name_the_part(self):
        for spec in ({"kind": "radial"}, {"kind": "axis"}, {"kind": "axis", "direction": [0, 0, 0]},
                     {"kind": "axis", "direction": [1, 2]}, 7):
            with self.subTest(spec=spec):
                with self.assertRaises(parts.MaterialAxisError) as caught:
                    parts.normalize_material_axis(spec, "Bamboo_Long")
                self.assertIn("P014", str(caught.exception))
                self.assertIn("Bamboo_Long", str(caught.exception))

    def test_study_validate_reports_bad_axis(self):
        doc = study_mod.empty_study()
        doc["parts"] = [{"name": "A", "material": "X", "material_axis": {"kind": "global"}},
                        {"name": "B", "material": "X", "material_axis": {"kind": "spiral"}}]
        problems = study_mod.validate(doc)
        self.assertEqual(len(problems), 1)
        self.assertIn("part B", problems[0])

    def test_materials_axes_for_the_dialog(self):
        self.assertEqual(materials.AXES, ("global", "cylinder_axis"))
        self.assertEqual(materials.import_text(
            "# optifem-units: stress=MPa density=kg/m3\nname,density,E,nu,yield\nS,1,1,0.3,1\n",
            axis="cylindrical")[0]["axis"], "cylindrical")


class _Vec:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


class Cylinder:
    def __init__(self, axis):
        self.Axis = _Vec(*axis)


class Plane:
    Axis = _Vec(0, 0, 1)


class _Face:
    def __init__(self, surface, area):
        self.Surface, self.Area = surface, area


class _Shape:
    def __init__(self, faces):
        self.Faces = faces


def tube_shape(axis, cross=(0, 0, 1), outer=40.0, inner=30.0, length=300.0, holes=2):
    """Faces of a tube along `axis` with cross bolt holes and split outer face."""
    faces = [_Face(Cylinder(axis), math.pi * outer * length / 2),
             _Face(Cylinder([-v for v in axis]), math.pi * outer * length / 2),
             _Face(Cylinder(axis), math.pi * inner * length),
             _Face(Plane(), 500.0), _Face(Plane(), 500.0)]
    for _ in range(holes):
        faces.append(_Face(Cylinder(cross), math.pi * 13.5 * 5.0))
    return _Shape(faces)


class TestCylinderAxis(unittest.TestCase):
    def test_tube_axis_beats_bolt_holes(self):
        axis = [0.0, 0.906307787, 0.422618262]
        found = parts.main_cylinder_axis(parts.cylinder_faces(tube_shape(axis, holes=6)))
        for a, b in zip(found, axis):
            self.assertAlmostEqual(a, b, places=9)

    def test_sign_is_canonical(self):
        found = parts.main_cylinder_axis(parts.cylinder_faces(tube_shape([-1.0, 0.0, 0.0])))
        self.assertEqual(found, [1.0, 0.0, 0.0])

    def test_no_cylinder(self):
        self.assertIsNone(parts.main_cylinder_axis(parts.cylinder_faces(
            _Shape([_Face(Plane(), 10.0)]))))

    def test_resolve_part_axes_per_part(self):
        legs = {"Bamboo_Short": tube_shape([1, 0, 0]),
                "Bamboo_Long": tube_shape([0, 0.906307787, 0.422618262]),
                "Plate": _Shape([_Face(Plane(), 10.0)])}
        axes = {"Bamboo_Short": {"kind": "cylinder_axis"},
                "Bamboo_Long": {"kind": "cylinder_axis"},
                "Plate": {"kind": "axis", "direction": [0, 0, 3]}}
        out = parts.resolve_part_axes(axes, legs)
        self.assertEqual(out["Bamboo_Short"], [1.0, 0.0, 0.0])
        self.assertAlmostEqual(out["Bamboo_Long"][1], 0.906307787, places=8)
        self.assertEqual(out["Plate"], [0.0, 0.0, 1.0])

    def test_cylinder_axis_without_cylinder_is_refused(self):
        with self.assertRaises(parts.MaterialAxisError) as caught:
            parts.resolve_part_axes({"Plate": {"kind": "cylinder_axis"}},
                                    {"Plate": _Shape([_Face(Plane(), 10.0)])})
        self.assertIn("P014", str(caught.exception))
        self.assertIn("Plate", str(caught.exception))


CSV = ("# optifem-units: stress=MPa density=kg/m3\n"
       "name,density,E,nu,yield,E1,E2,E3,nu12,nu13,nu23,G12,G13,G23\n"
       "Steel,7800,210000,0.3,250,,,,,,,,,\n"
       "Bamboo_Moso (orthotropic),630,,,45,12000,1000,1000,0.3,0.3,0.4,800,800,300\n")


class TestJobCarriesAxes(unittest.TestCase):
    def job(self, parts_list):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "materials.csv").write_text(CSV, encoding="utf-8")
            doc = study_mod.empty_study()
            doc["parts"] = parts_list
            return runner.study_to_job(doc, {}, Path(tmp) / "model.FCStd", tmp)

    def test_orthotropic_parts_get_axes(self):
        job = self.job([
            {"name": "Leg", "material": "Bamboo_Moso (orthotropic)",
             "material_axis": {"kind": "cylinder_axis"}},
            {"name": "Leg2", "material": "Bamboo_Moso (orthotropic)",
             "material_axis": {"kind": "global"}},
            {"name": "Pin", "material": "Steel", "material_axis": {"kind": "cylinder_axis"}}])
        self.assertEqual(job["part_axes"], {"Leg": {"kind": "cylinder_axis"}})
        self.assertEqual(job["materials"]["Bamboo_Moso (orthotropic)"]["yield"], 45.0)

    def test_isotropic_study_job_has_no_axes_key(self):
        job = self.job([{"name": "Pin", "material": "Steel",
                         "material_axis": {"kind": "global"}}])
        self.assertNotIn("part_axes", job)


class TestShippedTable(unittest.TestCase):
    def test_shipped_table_has_both_bamboo_rows(self):
        path = ROOT / "Mod" / "OptiFEM" / "resources" / "materials" / "materials.csv"
        rows = materials.lookup(materials.import_csv(path))
        iso = rows["Bamboo_Moso"]
        ortho = rows["Bamboo_Moso (orthotropic)"]
        self.assertEqual((iso["model"], iso["E"], iso["nu"], iso["yield"]),
                         ("isotropic", 12000.0, 0.3, 45.0))
        self.assertEqual(ortho["model"], "orthotropic")
        self.assertEqual([ortho[k] for k in materials.ORTHOTROPIC_COLUMNS],
                         [12000.0, 1000.0, 1000.0, 0.3, 0.3, 0.4, 800.0, 800.0, 300.0])
        self.assertEqual((ortho["yield"], ortho["density"]), (45.0, 630.0))
        self.assertEqual(materials.orthotropic_problems(ortho), [])


if __name__ == "__main__":
    unittest.main()
