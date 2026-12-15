"""T-141: mass from the variant mesh, with declared/box/mesh fallbacks."""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck

_spec = importlib.util.spec_from_file_location(
    "optifem_worker_t141", ROOT / "Mod" / "OptiFEM" / "worker.py")
worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker)

_spec_run = importlib.util.spec_from_file_location(
    "run_study_t141", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec_run)
_spec_run.loader.exec_module(run_study)


def cube_mesh(size=10.0, name="Cube"):
    corners = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
               (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]
    nodes = {}
    for index, (x, y, z) in enumerate(corners, 1):
        nodes[index] = deck.Node(index, x * size, y * size, z * size)
    elements = {1: deck.Element(1, "C3D8", (1, 2, 3, 4, 5, 6, 7, 8))}
    mesh = deck.Mesh(nodes, elements)
    mesh.element_sets[name] = {1}
    return mesh


def two_cube_mesh(size=10.0):
    mesh = cube_mesh(size, "Part1")
    offset = 8
    for index in range(1, 9):
        source = mesh.nodes[index]
        new_id = index + offset
        mesh.nodes[new_id] = deck.Node(new_id, source.x + size, source.y, source.z)
    mesh.elements[2] = deck.Element(2, "C3D8",
                                    tuple(range(1 + offset, 9 + offset)))
    mesh.element_sets["Part2"] = {2}
    return mesh


def job(density=2700.0, declared=None, parameters=None, part="Cube", parts=None):
    return {"materials": {"Alu": {"density": density}},
            "part_materials": {name: "Alu" for name in (parts or [part])},
            "parts": list(parts or [part]),
            "part_volumes": declared or {},
            "parameters": parameters or [],
            "material": {"density": density}}


class TestVariantMass(unittest.TestCase):
    def test_cube_volume_gives_expected_mass(self):
        mass, source, parts, excluded = worker._variant_mass(cube_mesh(10.0), job())
        self.assertEqual(source, "mesh")
        self.assertEqual(parts, ["Cube"])
        self.assertEqual(excluded, [])
        self.assertAlmostEqual(mass, 0.0027, places=12)

    def test_two_part_declared_volumes_sum(self):
        mesh = two_cube_mesh(10.0)
        mass, source, _parts, _excluded = worker._variant_mass(
            mesh, job(density=630.0, declared={"Part1": 17905.7, "Part2": 6283.2},
                      parts=["Part1", "Part2"]))
        self.assertEqual(source, "declared")
        self.assertAlmostEqual(mass, 0.015239007, places=12)

    def test_box_dims_used_before_mesh(self):
        parameters = [{"name": "Length", "value": 20.0},
                      {"name": "Width", "value": 20.0},
                      {"name": "Height", "value": 20.0}]
        mass, source, _parts, _excluded = worker._variant_mass(
            cube_mesh(10.0), job(parameters=parameters))
        self.assertEqual(source, "box")
        self.assertAlmostEqual(mass, 8000.0 * 2700.0 * 1e-9, places=12)

    def test_declared_beats_box_and_mesh(self):
        parameters = [{"name": "Length", "value": 20.0},
                      {"name": "Width", "value": 20.0},
                      {"name": "Height", "value": 20.0}]
        mass, source, _parts, _excluded = worker._variant_mass(
            cube_mesh(10.0), job(declared={"Cube": 1000.0}, parameters=parameters))
        self.assertEqual(source, "declared")
        self.assertAlmostEqual(mass, 0.0027, places=12)

    def test_partial_declaration_falls_through_to_mesh(self):
        mesh = two_cube_mesh(10.0)
        mass, source, _parts, _excluded = worker._variant_mass(
            mesh, job(declared={"Part1": 1000.0}, parts=["Part1", "Part2"]))
        self.assertEqual(source, "mesh")
        self.assertAlmostEqual(mass, 2000.0 * 2700.0 * 1e-9, places=12)

    def test_only_study_parts_count_and_extras_are_listed(self):
        mesh = two_cube_mesh(10.0)
        for name, shift in (("Outer", 40.0), ("Inner", 80.0)):
            mesh.element_sets[name] = {1}
            mesh.elements[3 if name == "Outer" else 4] = mesh.elements[1]
            mesh.nodes[1] = mesh.nodes[1]
        mesh.element_sets["EALL"] = set(mesh.elements)
        mass, source, parts, excluded = worker._variant_mass(
            mesh, job(density=630.0, parts=["Part1", "Part2"]))
        self.assertEqual(source, "mesh")
        self.assertEqual(parts, ["Part1", "Part2"])
        self.assertIn("Outer", excluded)
        self.assertIn("Inner", excluded)
        self.assertNotIn("EALL", excluded)
        self.assertAlmostEqual(mass, 2000.0 * 630.0 * 1e-9, places=12)

    def test_referenced_part_without_mesh_fails(self):
        with self.assertRaises(ValueError) as ctx:
            worker._variant_mass(cube_mesh(10.0), job(parts=["Cube", "Ghost"]))
        self.assertIn("Ghost", str(ctx.exception))
        self.assertIn("P001", str(ctx.exception))

    def test_cad_volume_used_before_mesh(self):
        mesh = two_cube_mesh(10.0)
        cad = {"Part1": 1200.0, "Part2": 300.0}
        mass, source, parts, _excluded = worker._variant_mass(
            mesh, job(density=2700.0, parts=["Part1", "Part2"]), cad)
        self.assertEqual(source, "cad")
        self.assertAlmostEqual(mass, 1500.0 * 2700.0 * 1e-9, places=12)

    def test_cad_mass_is_mesh_independent_within_half_a_percent(self):
        coarse = two_cube_mesh(10.0)
        fine = two_cube_mesh(5.0)   # half-size cubes, same CAD volume declared
        cad = {"Part1": 1000.0, "Part2": 1000.0}
        job_kw = dict(density=2700.0, parts=["Part1", "Part2"])
        coarse_mass = worker._variant_mass(coarse, job(**job_kw), cad)[0]
        fine_mass = worker._variant_mass(fine, job(**job_kw), cad)[0]
        self.assertAlmostEqual(coarse_mass, fine_mass, places=12)
        self.assertLessEqual(abs(coarse_mass - fine_mass) / coarse_mass, 0.005)

    def test_declared_volumes_still_beat_cad(self):
        mesh = cube_mesh(10.0)
        mass, source, _parts, _ex = worker._variant_mass(
            mesh, job(declared={"Cube": 1000.0}), {"Cube": 5000.0})
        self.assertEqual(source, "declared")
        self.assertAlmostEqual(mass, 0.0027, places=12)

    def test_cad_precedes_mesh_so_coarse_mesh_keeps_the_ranking(self):
        coarse = two_cube_mesh(10.0)
        fine = two_cube_mesh(5.0)
        cad = {"Part1": 900.0, "Part2": 100.0}
        job_kw = dict(density=2700.0, parts=["Part1", "Part2"])
        self.assertEqual(worker._variant_mass(coarse, job(**job_kw), cad)[0],
                         worker._variant_mass(fine, job(**job_kw), cad)[0])

    def test_fast_path_picks_lightest_not_row_zero(self):
        run_study.STRESS_LIMIT_MPA = 30.0
        run_study.DISP_LIMIT_MM = 5.0
        selected = run_study._select_fast_candidate(
            [0.02, 0.01, 0.015], [10.0, 20.0, 15.0], [0.1, 0.1, 0.1])
        self.assertEqual(selected, (1, 0.01))


if __name__ == "__main__":
    unittest.main()
