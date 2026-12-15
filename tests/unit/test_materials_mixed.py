"""T-102: mixed isotropic/orthotropic materials, exact resolution, no MAT."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, materials, runner  # noqa: E402

CSV = """# optifem-units: stress=MPa density=kg/m3
name,density,E,nu,yield,E1,E2,E3,nu12,nu13,nu23,G12,G13,G23
Steel,7.85e-9,210000,0.3,250,,,,,,,,
Bamboo_Moso,6.3e-10,,, ,9800,900,700,0.30,0.30,0.35,600,500,450
"""


def mesh():
    m = deck.Mesh(nodes={}, elements={})
    for index in range(8):
        m.nodes[index + 1] = deck.Node(index + 1, float(index), 0.0, 0.0)
    m.elements[1] = deck.Element(1, "C3D8", (1, 2, 3, 4, 5, 6, 7, 8))
    m.element_sets["Pad"] = {1}
    return m


class TestMixedCsv(unittest.TestCase):
    def rows(self):
        return materials.import_text(CSV, source="mixed.csv")

    def test_both_models_parse(self):
        by_name = materials.lookup(self.rows())
        self.assertEqual(by_name["Steel"]["model"], "isotropic")
        self.assertEqual(by_name["Bamboo_Moso"]["model"], "orthotropic")
        self.assertAlmostEqual(by_name["Bamboo_Moso"]["E1"], 9800.0)

    def test_incomplete_orthotropic_row_is_rejected(self):
        broken = CSV.replace("G23", "G23").replace("450", "")
        with self.assertRaises(materials.MaterialError) as caught:
            materials.import_text(broken)
        self.assertIn("orthotropic", str(caught.exception))

    def test_missing_material_p012_names_part_and_available(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("run_study_t102", ROOT / "run_study.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "materials.csv").write_text(CSV)
            study = {"parts": [{"name": "Pad", "material": "Bamboo_MosoX"}],
                     "materials_file": "materials.csv"}
            path = base / "study.json"
            path.write_text(json.dumps(study))
            message = module._material_check(str(path))
        self.assertIn("P012", message)
        self.assertIn("Pad uses 'Bamboo_MosoX'", message)
        self.assertIn("Steel", message)
        self.assertIn("Bamboo_Moso", message)

    def test_present_materials_pass(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("run_study_t102b", ROOT / "run_study.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "materials.csv").write_text(CSV)
            study = {"parts": [{"name": "Pad", "material": "Steel"},
                               {"name": "Tube", "material": "Bamboo_Moso"}],
                     "materials_file": "materials.csv"}
            path = base / "study.json"
            path.write_text(json.dumps(study))
            self.assertIsNone(module._material_check(str(path)))


class TestDeckCards(unittest.TestCase):
    def build(self, rows, part_materials):
        return deck.build({"title": "t", "materials": rows,
                           "part_materials": part_materials,
                           "steps": [{"loads": [], "boundaries": []}],
                           "pretensions": [], "surfaces": [], "beam_bolt": None},
                          mesh=mesh())

    def test_orthotropic_card_and_expansion(self):
        by_name = materials.lookup(materials.import_text(CSV))
        by_name["Bamboo_Moso"]["thermal_expansion"] = 4.5e-6
        text = self.build(by_name, {"Pad": "Bamboo_Moso"})
        # T-251: ENGINEERING CONSTANTS, 8 + (G23, temperature) on two lines;
        # one expansion coefficient is an isotropic *EXPANSION.
        self.assertIn("*ELASTIC, TYPE=ENGINEERING CONSTANTS\n"
                      "9800, 900, 700, 0.3, 0.3, 0.35, 600, 500\n450, 0\n", text)
        self.assertIn("*EXPANSION\n4.5e-06", text)
        self.assertNotIn("TYPE=ORTHO", text)

    def test_isotropic_card_is_unchanged(self):
        by_name = materials.lookup(materials.import_text(CSV))
        text = self.build({"Steel": by_name["Steel"]}, {"Pad": "Steel"})
        self.assertIn("*ELASTIC\n210000, 0.3", text)
        self.assertNotIn("TYPE=ORTHO", text)

    def test_no_placeholder_mat_anywhere(self):
        by_name = materials.lookup(materials.import_text(CSV))
        text = self.build(by_name, {"Pad": "Steel"})
        self.assertNotIn("NAME=MAT\n", text)
        self.assertNotIn("MATERIAL=MAT", text)

    def test_resolution_rejects_missing_material(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "materials.csv").write_text(CSV)
            study = {"parts": [{"name": "Pad", "material": "Nope"}],
                     "materials_file": "materials.csv"}
            with self.assertRaises(ValueError) as caught:
                runner.resolve_materials(study, base)
        self.assertIn("P012", str(caught.exception))
        self.assertIn("Nope", str(caught.exception))

    def test_resolution_returns_both_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "materials.csv").write_text(CSV)
            study = {"parts": [{"name": "Pad", "material": "Steel"},
                               {"name": "Tube", "material": "Bamboo_Moso"}],
                     "materials_file": "materials.csv"}
            resolved, part_materials = runner.resolve_materials(study, base)
        self.assertEqual(sorted(resolved), ["Bamboo_Moso", "Steel"])
        self.assertEqual(part_materials, {"Pad": "Steel", "Tube": "Bamboo_Moso"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
