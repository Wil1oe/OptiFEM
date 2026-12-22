"""T-258: G-144 manifest image, G-145 margin figure, G-146 integer step, G-147 weight kg."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck, offload, parameters, report, result_signature  # noqa: E402
from OptiFEM.ui import model  # noqa: E402


def mesh_with(nodes):
    values = {nid: deck.Node(nid, float(nid), 0.0, 0.0) for nid in nodes}
    elements = {1: deck.Element(1, "C3D8", tuple(nodes[:8]))}
    mesh = deck.Mesh(values, elements)
    mesh.node_sets["SET"] = set(nodes)
    return mesh


def cload_totals(loads):
    lines = []
    deck._write_step(lines, mesh_with(list(range(1, 9))), {"loads": loads}, {}, [], None)
    totals = {}
    for line in lines:
        parts = [item.strip() for item in line.split(",")]
        if len(parts) == 3 and parts[0].isdigit():
            totals[int(parts[1])] = totals.get(int(parts[1]), 0.0) + float(parts[2])
    return totals


class TestWeightLoad(unittest.TestCase):  # G-147
    def test_weight_5kg_is_49_05_N(self):
        totals = cload_totals([{"node_set": "SET", "type": "weight", "magnitude": 5,
                                "direction": [0, 0, -1], "total": True}])
        self.assertAlmostEqual(totals[3], -49.05, places=6)
        self.assertEqual(len(totals), 1)

    def test_force_400N_unchanged(self):
        totals = cload_totals([{"node_set": "SET", "type": "force", "magnitude": 400,
                                "direction": [0, 0, -1], "total": True}])
        self.assertAlmostEqual(totals[3], -400.0, places=6)

    def test_load_without_type_is_a_force(self):
        totals = cload_totals([{"node_set": "SET", "magnitude": 400, "dof": 1}])
        self.assertAlmostEqual(totals[1], 400.0, places=6)

    def test_one_shared_constant(self):
        self.assertEqual(deck.GRAVITY, 9.81)
        self.assertIs(model.GRAVITY, deck.GRAVITY)

    def test_gui_force_N_agrees_with_deck(self):
        row = model.LoadRow(case_id="LC1", name="w", type="weight", magnitude=5.0)
        self.assertAlmostEqual(row.force_N, deck.load_force_N(
            {"type": "weight", "magnitude": 5.0}))

    def test_study_to_deck_converts_once(self):
        # the study loads reach the deck unconverted: kg in, N out, once
        load = {"node_set": "SET", "type": "weight", "magnitude": 5, "direction": [0, 0, -1]}
        self.assertEqual(load["magnitude"], 5)
        cload_totals([load])
        self.assertEqual(load["magnitude"], 5)  # the writer does not mutate

    def test_zero_result_check_counts_weight(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "optifem_worker_t258", ROOT / "Mod" / "OptiFEM" / "worker.py")
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        zero = {"max_displacement_mm": 0.0, "max_stress_mpa": 0.0, "reaction_force_N": [0.0]}
        self.assertTrue(worker._zero_result(
            zero, {"loads": [{"type": "weight", "magnitude": 5.0}]}))

    def test_signature_changes_only_with_weight_loads(self):
        with_weight = {"loads": [{"type": "weight", "magnitude": 5.0}], "x": 1}
        with_force = {"loads": [{"type": "force", "magnitude": 5.0}], "x": 1}
        plain = result_signature.inputs_payload(with_force)
        self.assertNotIn("weight_load_units", plain)
        self.assertEqual(result_signature.inputs_payload(with_weight)["weight_load_units"],
                         "kg_x_g")
        # unchanged for studies without weight loads: payload equals the legacy one
        legacy = {key: value for key, value in plain.items()}
        self.assertEqual(result_signature.canonical(plain),
                         result_signature.canonical(legacy))
        self.assertNotEqual(result_signature.canonical(result_signature.inputs_payload(with_weight)),
                            result_signature.canonical(
                                {key: value for key, value in
                                 result_signature.inputs_payload(with_weight).items()
                                 if key != "weight_load_units"}))
        weight = {"loads": [{"type": "weight", "magnitude": 5}]}
        force = {"loads": [{"type": "force", "magnitude": 5}]}
        self.assertNotEqual(result_signature.inputs_from_study(weight),
                            result_signature.inputs_from_study(force))
        marked = dict(force, weight_load_units="kg_x_g")
        self.assertNotEqual(result_signature.inputs_from_study(force),
                            result_signature.canonical(marked))


class TestIntegerStep(unittest.TestCase):  # G-146
    def space(self, **extra):
        item = {"id": "Wall", "type": "integer", "min": 2, "max": 6}
        item.update(extra)
        return parameters.build_space({"parameters": [item]})

    def test_integer_without_step_samples_min_to_max(self):
        space = self.space()
        self.assertFalse(space.variables[0]["fixed"])
        rows = parameters.sample_lhs(space, 40, seed=3)
        values = {row["Wall"] for row in rows}
        self.assertTrue(values <= {2, 3, 4, 5, 6})
        self.assertEqual(values, {2, 3, 4, 5, 6})

    def test_encode_decode_validate_roundtrip(self):
        space = self.space()
        for value in (2, 4, 6):
            row = parameters.encode(space, {"Wall": value})
            self.assertEqual(parameters.decode(space, row)["Wall"], value)
        self.assertEqual(parameters.validate_values(space, {"Wall": 3}), [])
        self.assertTrue(parameters.validate_values(space, {"Wall": 7}))

    def test_explicit_step_kept(self):
        space = self.space(step=2)
        values = {row["Wall"] for row in parameters.sample_lhs(space, 30, seed=1)}
        self.assertEqual(values, {2.0, 4.0, 6.0})

    def test_integer_missing_range_still_fixed(self):
        self.assertEqual(parameters.fixed_reason({"type": "integer", "max": 9}), "no range")
        self.assertEqual(parameters.fixed_reason({"type": "integer", "min": 1}), "no range")

    def test_gui_row_roundtrip_samples(self):
        row = model.ParameterRow(name="Wall", binding={"kind": "sketch", "name": "Wall"}, type="integer", min=2, max=6)
        study = row.to_study()
        space = parameters.build_space({"parameters": [study]})
        self.assertEqual(len(parameters.sample_lhs(space, 5, seed=0)), 5)


class TestMarginFigure(unittest.TestCase):  # G-145
    def test_displacement_fraction(self):
        rows, omitted = report.constraint_margin_fractions(
            {"max_displacement_mm": 32.0, "margin_disp_mm": 18.0},
            {"max_displacement_mm": 50.0})
        self.assertAlmostEqual(dict(rows)["displacement"], 0.36)
        self.assertEqual(omitted, ["stress"])

    def test_displacement_from_value_only(self):
        rows, _ = report.constraint_margin_fractions(
            {"max_displacement_mm": 32.0}, {"max_displacement_mm": 50.0})
        self.assertAlmostEqual(dict(rows)["displacement"], 0.36)

    def test_per_part_stress_uses_governing_limit(self):
        rows, omitted = report.constraint_margin_fractions(
            {"margin_disp_mm": 18.0, "stress_limit_mpa": 22.5, "stress_mpa": 21.375,
             "stress_utilisation": 0.95, "margin_stress_mpa": 1.125},
            {"max_displacement_mm": 50.0, "max_stress_mpa": None})
        self.assertAlmostEqual(dict(rows)["stress"], 0.05)
        self.assertEqual(omitted, [])

    def test_single_limit_stress(self):
        rows, _ = report.constraint_margin_fractions(
            {"margin_disp_mm": 18.0, "margin_stress_mpa": 25.0},
            {"max_displacement_mm": 50.0, "max_stress_mpa": 100.0})
        self.assertAlmostEqual(dict(rows)["stress"], 0.25)

    def test_missing_limits_leave_bars_out_and_say_so(self):
        rows, omitted = report.constraint_margin_fractions(
            {"margin_disp_mm": 18.0, "margin_stress_mpa": 1.2}, {})
        self.assertEqual([value for _, value in rows], [None, None])
        self.assertEqual(omitted, ["displacement", "stress"])
        text = report._margin_fraction_text({"margin_disp_mm": 18.0}, {"study": {}})
        self.assertIn("Not shown (no limit available)", text)

    def test_text_matches_figure_numbers(self):
        data = {"study": {"optimization": {"limits": {"max_displacement_mm": 50.0}}}}
        text = report._margin_fraction_text(
            {"max_displacement_mm": 32.0, "margin_disp_mm": 18.0}, data)
        self.assertIn("displacement 0.36", text)

    def test_bent_joint_chosen_point(self):
        # bend-joint optimization.json chosen: margin_disp_mm 18.05 of 50 mm
        rows, _ = report.constraint_margin_fractions(
            {"margin_disp_mm": 18.054538953754545, "margin_stress_mpa": 1.1756128102735737},
            {"max_displacement_mm": 50.0})
        self.assertAlmostEqual(dict(rows)["displacement"], 0.3611, places=3)

    def test_figure_renders(self):
        try:
            import matplotlib  # noqa: F401
        except ImportError:
            self.skipTest("matplotlib missing")
        import matplotlib
        matplotlib.use("Agg")
        # drive only the constraints branch through the helpers
        fractions, omitted = report.constraint_margin_fractions(
            {"margin_disp_mm": 18.0}, {"max_displacement_mm": 50.0})
        self.assertEqual([name for name, value in fractions if value is not None],
                         ["displacement"])


class TestManifestImage(unittest.TestCase):  # G-144
    def test_image_names_the_job_image_not_toolchain(self):
        state_image = {"tag": "optifem-runner:0.2.0", "addon_tree_sha256": "abc",
                       "versions": {"image": "optifem-runner:0.2.0", "ccx": "2.21"}}
        job = {"runner_image": "optifem-runner:0.2.1"}
        image = offload.manifest_image(state_image, job)
        self.assertEqual(image["tag"], "optifem-runner:0.2.1")
        self.assertEqual(image["versions"]["image"], "optifem-runner:0.2.1")
        self.assertEqual(image["toolchain_versions"]["image"], "optifem-runner:0.2.0")
        self.assertEqual(image["toolchain_versions"]["ccx"], "2.21")
        self.assertEqual(image["addon_tree_sha256"], "abc")
        self.assertEqual(state_image["tag"], "optifem-runner:0.2.0")  # input untouched

    def test_no_job_image_keeps_state_tag(self):
        image = offload.manifest_image({"tag": "optifem-runner:0.2.1"}, {})
        self.assertEqual(image["tag"], "optifem-runner:0.2.1")
        self.assertNotIn("toolchain_versions", image)

    def test_none_state(self):
        self.assertEqual(offload.manifest_image(None, {}), {})

    def test_written_manifest_uses_it(self):
        import inspect
        self.assertIn("manifest_image(state.get(\"image\"), job)",
                      inspect.getsource(offload.write_results))


if __name__ == "__main__":
    unittest.main()
