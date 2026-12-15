"""T-210 (G-065): one ELSET and one *SOLID SECTION per part, own material."""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, materials, mesh as mesh_mod, runner  # noqa: E402

MATERIALS = {"Soft Wood (Plug)": {"E": 1000.0, "nu": 0.3, "density": 700.0},
             "Stiff": {"E": 200000.0, "nu": 0.3, "density": 7800.0}}


def part_mesh(x0):
    nodes = {}
    corners = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
               (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]
    for index, (x, y, z) in enumerate(corners, 1):
        nodes[index] = deck.Node(index, x + x0, float(y), float(z))
    elements = {1: deck.Element(1, "C3D8", tuple(range(1, 9)))}
    return deck.Mesh(nodes, elements)


def two_part_mesh():
    return mesh_mod.merge_part_meshes({"Body": part_mesh(0.0), "Body001": part_mesh(5.0)})


def build(part_materials, materials_rows=None, mesh=None):
    return deck.build({"title": "t", "materials": materials_rows or MATERIALS,
                       "part_materials": part_materials,
                       "steps": [{"loads": [], "boundaries": []}],
                       "pretensions": [], "surfaces": [], "beam_bolt": None},
                      mesh=mesh or two_part_mesh())


def sections(text):
    out = {}
    for line in text.splitlines():
        if line.startswith("*SOLID SECTION"):
            fields = dict(item.strip().split("=", 1) for item in line.split(",")[1:])
            out[fields["ELSET"]] = fields["MATERIAL"]
    return out


def element_sets(text):
    sets = {}
    current = None
    for line in text.splitlines():
        if line.startswith("*"):
            current = None
            if line.upper().startswith("*ELSET, ELSET="):
                current = line.split("=", 1)[1].strip()
                sets[current] = set()
            continue
        if current is not None:
            sets[current].update(int(item) for item in line.split(",") if item.strip())
    return sets


class TestPartSections(unittest.TestCase):
    def test_two_parts_get_their_own_material(self):
        text = build({"Body": "Stiff", "Body001": "Soft Wood (Plug)"})
        self.assertEqual(sections(text), {"Body": "Stiff", "Body001": "Soft Wood (Plug)"})
        self.assertNotIn("ELSET=EALL, MATERIAL", text)
        self.assertIn("*MATERIAL, NAME=Stiff\n*ELASTIC\n200000, 0.3", text)
        self.assertIn("*MATERIAL, NAME=Soft Wood (Plug)\n*ELASTIC\n1000, 0.3", text)
        sets = element_sets(text)
        covered = [eid for name in sections(text) for eid in sets[name]]
        self.assertEqual(sorted(covered), sorted(two_part_mesh().elements))
        self.assertEqual(len(covered), len(set(covered)))

    def test_missing_part_material_names_the_part(self):
        with self.assertRaises(deck.DeckError) as caught:
            build({"Body": "Stiff"})
        self.assertIn("Body001", str(caught.exception))
        self.assertIn("material", str(caught.exception))

    def test_unresolved_material_names_the_part(self):
        with self.assertRaises(deck.DeckError) as caught:
            build({"Body": "Stiff", "Body001": "Unobtainium"})
        self.assertIn("Body001", str(caught.exception))
        self.assertIn("Unobtainium", str(caught.exception))

    def test_part_without_mesh_is_an_error(self):
        with self.assertRaises(deck.DeckError) as caught:
            build({"Body": "Stiff", "Body001": "Stiff", "Ghost": "Stiff"})
        self.assertIn("Ghost", str(caught.exception))

    def test_several_materials_without_part_map_is_an_error(self):
        with self.assertRaises(deck.DeckError):
            build({})

    def test_single_material_without_part_map_keeps_eall(self):
        text = build({}, {"Stiff": MATERIALS["Stiff"]})
        self.assertEqual(sections(text), {"EALL": "Stiff"})

    def test_orthotropic_part_keeps_orthotropic_card(self):
        csv = ("# optifem-units: stress=MPa density=kg/m3\n"
               "name,density,E,nu,yield,E1,E2,E3,nu12,nu13,nu23,G12,G13,G23\n"
               "Steel,7800,210000,0.3,250,,,,,,,,\n"
               "Bamboo_Moso,630,,, ,9800,900,700,0.30,0.30,0.35,600,500,450\n")
        rows = materials.lookup(materials.import_text(csv))
        text = build({"Body": "Bamboo_Moso", "Body001": "Steel"}, rows)
        self.assertEqual(sections(text), {"Body": "Bamboo_Moso", "Body001": "Steel"})
        self.assertIn("*ELASTIC, TYPE=ENGINEERING CONSTANTS", text)

    def test_resolve_materials_has_no_silent_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            study = {"parts": [{"name": "Body", "material": "Bamboo_Moso"}],
                     "materials_file": "missing.csv",
                     "material": {"name": "Steel", "E": 210000, "nu": 0.3}}
            with self.assertRaises(ValueError) as caught:
                runner.resolve_materials(study, Path(tmp))
        self.assertIn("P012", str(caught.exception))
        self.assertIn("Body", str(caught.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
