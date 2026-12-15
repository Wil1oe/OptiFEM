"""G-098: mass = sum(V_part x rho_part), each part at its own material density.

Two parts with different densities for every volume source (declared, box,
CAD, mesh) in the worker, the study-level fallback in the CLI, the export row,
and the shared helper core.mass. Hermetic: no FreeCAD, ccx or gmsh.
"""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck
from OptiFEM.core import mass as mass_mod

_spec = importlib.util.spec_from_file_location(
    "optifem_worker_g098", ROOT / "Mod" / "OptiFEM" / "worker.py")
worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker)

_spec_run = importlib.util.spec_from_file_location("run_study_g098", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec_run)
_spec_run.loader.exec_module(run_study)

BAMBOO = 630.0
ASH = 700.0
# Mesh volumes of the two unit cubes below (size 10 -> 1000 mm3 each).
CUBE_MM3 = 1000.0


def two_cube_mesh(size=10.0):
    corners = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
               (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]
    nodes = {}
    for index, (x, y, z) in enumerate(corners, 1):
        nodes[index] = deck.Node(index, x * size, y * size, z * size)
        nodes[index + 8] = deck.Node(index + 8, x * size + size, y * size, z * size)
    elements = {1: deck.Element(1, "C3D8", tuple(range(1, 9))),
                2: deck.Element(2, "C3D8", tuple(range(9, 17)))}
    mesh = deck.Mesh(nodes, elements)
    mesh.element_sets["Body"] = {1}
    mesh.element_sets["Body001"] = {2}
    mesh.element_sets["EALL"] = {1, 2}
    return mesh


def two_part_job(declared=None, parameters=None, part_materials=None, materials=None,
                 fallback=None):
    return {
        "materials": materials if materials is not None else {
            "Bamboo_Moso": {"name": "Bamboo_Moso", "density": BAMBOO},
            "Ash": {"name": "Ash", "density": ASH}},
        "part_materials": part_materials if part_materials is not None else {
            "Body": "Bamboo_Moso", "Body001": "Ash"},
        "parts": ["Body", "Body001"],
        "part_volumes": declared or {},
        "parameters": parameters or [],
        # The job's study-level material is the first resolved row.
        "material": fallback if fallback is not None else {"name": "Bamboo_Moso",
                                                           "density": BAMBOO},
    }


def per_part(v_body, v_plug, rho_body=BAMBOO, rho_plug=ASH):
    return (v_body * rho_body + v_plug * rho_plug) * 1e-9


def mean_density(v_body, v_plug):
    return (v_body + v_plug) * (BAMBOO + ASH) / 2.0 * 1e-9


class TestHelper(unittest.TestCase):
    def test_mass_is_sum_of_volume_times_own_density(self):
        densities = mass_mod.part_densities(
            ["Body", "Body001"], {"B": {"density": BAMBOO}, "A": {"density": ASH}},
            {"Body": "B", "Body001": "A"})
        self.assertEqual(densities, {"Body": BAMBOO, "Body001": ASH})
        got = mass_mod.mass_kg({"Body": 188495.56, "Body001": 125663.71}, densities)
        self.assertAlmostEqual(got, per_part(188495.56, 125663.71), places=15)
        self.assertNotAlmostEqual(got, mean_density(188495.56, 125663.71), places=6)

    def test_unassigned_part_uses_the_study_material(self):
        densities = mass_mod.part_densities(
            ["Body", "Body001"], {"A": {"density": ASH}}, {"Body001": "A"},
            fallback={"name": "Steel", "density": 7850.0})
        self.assertEqual(densities, {"Body": 7850.0, "Body001": ASH})

    def test_unknown_material_names_part_and_material(self):
        with self.assertRaises(mass_mod.MassError) as ctx:
            mass_mod.part_densities(["Body001"], {"B": {"density": BAMBOO}},
                                    {"Body001": "Iroko"})
        text = str(ctx.exception)
        for token in ("P012", "Body001", "Iroko"):
            self.assertIn(token, text)

    def test_missing_or_zero_density_raises(self):
        for row in ({"name": "Ash"}, {"name": "Ash", "density": 0},
                    {"name": "Ash", "density": ""}, {"name": "Ash", "density": -1.0}):
            with self.assertRaises(mass_mod.MassError) as ctx:
                mass_mod.part_densities(["Body001"], {"Ash": row}, {"Body001": "Ash"})
            self.assertIn("Body001", str(ctx.exception))
            self.assertIn("Ash", str(ctx.exception))
            self.assertIn("density", str(ctx.exception))

    def test_mass_error_is_a_value_error(self):
        self.assertTrue(issubclass(mass_mod.MassError, ValueError))


class TestWorkerSources(unittest.TestCase):
    def test_declared_volumes(self):
        mass, source, parts, _ex = worker._variant_mass(
            two_cube_mesh(), two_part_job(declared={"Body": 188495.56, "Body001": 125663.71}))
        self.assertEqual(source, "declared")
        self.assertEqual(parts, ["Body", "Body001"])
        self.assertAlmostEqual(mass, per_part(188495.56, 125663.71), places=15)

    def test_cad_volumes(self):
        cad = {"Body": 78577.515452, "Body001": 73859.628684}
        mass, source, _parts, _ex = worker._variant_mass(two_cube_mesh(), two_part_job(), cad)
        self.assertEqual(source, "cad")
        self.assertAlmostEqual(mass, per_part(cad["Body"], cad["Body001"]), places=15)
        self.assertNotAlmostEqual(mass, mean_density(cad["Body"], cad["Body001"]), places=7)

    def test_mesh_volumes(self):
        mass, source, _parts, excluded = worker._variant_mass(two_cube_mesh(), two_part_job())
        self.assertEqual(source, "mesh")
        self.assertEqual(excluded, [])
        self.assertAlmostEqual(mass, per_part(CUBE_MM3, CUBE_MM3), places=15)

    def test_mesh_volumes_unequal_split(self):
        mesh = two_cube_mesh()
        mesh.element_sets["Body"] = {1, 2}   # Body 2000 mm3, Body001 1000 mm3
        mass, source, _parts, _ex = worker._variant_mass(mesh, two_part_job())
        self.assertEqual(source, "mesh")
        self.assertAlmostEqual(mass, per_part(2 * CUBE_MM3, CUBE_MM3), places=15)

    def test_box_with_one_shared_density(self):
        parameters = [{"name": "Length", "value": 20.0}, {"name": "Width", "value": 10.0},
                      {"name": "Height", "value": 5.0}]
        job = two_part_job(parameters=parameters,
                           part_materials={"Body": "Ash", "Body001": "Ash"})
        mass, source, _parts, _ex = worker._variant_mass(two_cube_mesh(), job)
        self.assertEqual(source, "box")
        self.assertAlmostEqual(mass, 1000.0 * ASH * 1e-9, places=15)

    def test_box_is_skipped_when_parts_have_different_densities(self):
        # One L x W x H volume cannot be split over two densities: the next
        # source (CAD) is used instead of a mean density.
        parameters = [{"name": "Length", "value": 20.0}, {"name": "Width", "value": 10.0},
                      {"name": "Height", "value": 5.0}]
        cad = {"Body": 600.0, "Body001": 400.0}
        mass, source, _parts, _ex = worker._variant_mass(
            two_cube_mesh(), two_part_job(parameters=parameters), cad)
        self.assertEqual(source, "cad")
        self.assertAlmostEqual(mass, per_part(600.0, 400.0), places=15)

    def test_single_part_unchanged(self):
        mesh = two_cube_mesh()
        job = {"materials": {"Alu": {"density": 2700.0}}, "part_materials": {"Body": "Alu"},
               "parts": ["Body"], "part_volumes": {}, "parameters": [],
               "material": {"density": 2700.0}}
        mass, source, parts, excluded = worker._variant_mass(mesh, job)
        self.assertEqual((source, parts, excluded), ("mesh", ["Body"], ["Body001"]))
        self.assertAlmostEqual(mass, 0.0027, places=15)

    def test_part_without_material_falls_back_to_study_material(self):
        job = two_part_job(part_materials={"Body001": "Ash"},
                           fallback={"name": "Steel", "density": 7850.0})
        mass, source, _parts, _ex = worker._variant_mass(
            two_cube_mesh(), job, {"Body": 100.0, "Body001": 200.0})
        self.assertEqual(source, "cad")
        self.assertAlmostEqual(mass, per_part(100.0, 200.0, 7850.0, ASH), places=15)

    def test_missing_density_raises_naming_part_and_material(self):
        job = two_part_job(materials={"Bamboo_Moso": {"density": BAMBOO},
                                      "Ash": {"name": "Ash"}})
        with self.assertRaises(ValueError) as ctx:
            worker._variant_mass(two_cube_mesh(), job, {"Body": 1.0, "Body001": 1.0})
        text = str(ctx.exception)
        self.assertIn("Body001", text)
        self.assertIn("Ash", text)
        self.assertEqual(worker._failure_code(ctx.exception), "P012")

    def test_unknown_material_raises(self):
        job = two_part_job(part_materials={"Body": "Bamboo_Moso", "Body001": "Iroko"})
        with self.assertRaises(ValueError) as ctx:
            worker._variant_mass(two_cube_mesh(), job)
        self.assertIn("Iroko", str(ctx.exception))
        self.assertIn("Body001", str(ctx.exception))


class TestCliFallback(unittest.TestCase):
    STUDY = {"material": {"name": "Bamboo_Moso", "density": BAMBOO},
             "parts": [{"name": "Body", "material": "Bamboo_Moso", "volume_mm3": 1000.0},
                       {"name": "Body001", "material": "Ash", "volume_mm3": 3000.0}]}
    TABLE = {"Bamboo_Moso": {"name": "Bamboo_Moso", "density": BAMBOO},
             "Ash": {"name": "Ash", "density": ASH}}

    def test_declared_volumes_use_each_parts_density(self):
        got = run_study._mass_from_values({}, self.STUDY, self.TABLE)
        self.assertAlmostEqual(got, per_part(1000.0, 3000.0), places=15)

    def test_part_material_not_in_table_raises(self):
        with self.assertRaises(ValueError) as ctx:
            run_study._mass_from_values({}, self.STUDY)   # only the inline material known
        self.assertIn("Body001", str(ctx.exception))
        self.assertIn("Ash", str(ctx.exception))

    def test_single_part_study_unchanged(self):
        study = {"material": {"density": 630.0},
                 "parts": [{"name": "Tube", "volume_mm3": 17905.7}]}
        self.assertAlmostEqual(run_study._mass_from_values({}, study),
                               17905.7 * 630.0 * 1e-9, places=15)

    def test_no_volume_and_no_box_is_unknown(self):
        study = {"material": {"name": "Bamboo_Moso", "density": BAMBOO},
                 "parts": [{"name": "Body", "material": "Bamboo_Moso"},
                           {"name": "Body001", "material": "Ash"}]}
        self.assertEqual(run_study._mass_from_values({"Bamboo_OD": 53.3}, study), 0.0)

    def test_direct_candidates_keep_the_worker_mass(self):
        records = [{"ok": True, "values": {"OD": 1.0},
                    "result": {"results": {"mass_kg": 0.1012, "mass_source": "cad",
                                           "max_stress_mpa": 1.0,
                                           "max_displacement_mm": 0.1}}}]
        rows = run_study._direct_candidates(records, self.STUDY, self.TABLE)
        self.assertAlmostEqual(rows[0]["mass_kg"], 0.1012, places=15)
        self.assertEqual(rows[0]["mass_source"], "cad")

    def test_export_row_reports_the_worker_mass(self):
        row = {"run_key": "doe:1", "run_id": 1, "batch": "doe", "status": "done",
               "failure_code": None, "reason": None, "param_hash": "h",
               "values": {"Bamboo_OD": 53.3},
               "result": {"results": {"mass_kg": 0.101206, "max_stress_mpa": 13.6,
                                      "max_displacement_mm": 0.27}, "mesh": {}},
               "result_path": Path("r.json"), "wall_time": 1.0}
        constraints = [{"name": "displacement", "unit": "mm", "limit": 3.75},
                       {"name": "stress", "unit": "MPa", "limit": 22.5}]
        study = {"material": {"name": "Bamboo_Moso", "density": BAMBOO},
                 "parts": [{"name": "Body", "material": "Bamboo_Moso"},
                           {"name": "Body001", "material": "Ash"}]}
        record = run_study._export_row(study, row, {"objectives": []}, constraints, self.TABLE)
        self.assertAlmostEqual(record["mass_kg"], 0.101206, places=15)
        failed = dict(row, status="failed", result=None)
        self.assertEqual(run_study._export_row(study, failed, {"objectives": []},
                                               constraints)["mass_kg"], "")

    def test_material_table_resolves_relative_to_base_document(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "materials.csv").write_text(
                "# optifem-units: stress=MPa density=kg/m3\n"
                "name,E,nu,density,yield\n"
                "Bamboo_Moso,12000,0.30,630,45\n"
                "Ash,12000,0.30,700,45\n", encoding="utf-8")
            (base / "model.FCStd").write_bytes(b"")
            study = dict(self.STUDY, base_document="model.FCStd")
            table = run_study._study_material_table(study, base / "study.json")
            self.assertIsNotNone(table)
            got = run_study._mass_from_values({}, study, table)
            self.assertAlmostEqual(got, per_part(1000.0, 3000.0), places=12)


if __name__ == "__main__":
    unittest.main()
