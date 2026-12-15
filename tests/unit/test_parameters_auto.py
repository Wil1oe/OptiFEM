"""T-097: derived fixed status, one-shot auto-fill, failure visibility."""

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import parameters  # noqa: E402
from OptiFEM.ui import model  # noqa: E402

import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("run_study_t097", ROOT / "run_study.py")
run_study = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(run_study)


class TestInference(unittest.TestCase):
    def test_missing_max_is_fixed_with_reason(self):
        self.assertEqual(parameters.fixed_reason({"type": "continuous", "min": 1.0}), "no range")

    def test_missing_min_is_fixed_with_reason(self):
        self.assertEqual(parameters.fixed_reason({"type": "integer", "max": 9}), "no range")

    def test_non_positive_step_is_fixed(self):
        self.assertEqual(parameters.fixed_reason({"type": "continuous", "min": 0, "max": 1,
                                                 "step": 0}), "invalid step")

    def test_discrete_without_values_is_fixed(self):
        self.assertEqual(parameters.fixed_reason({"type": "discrete", "values": []}), "no values")

    def test_derived_is_fixed(self):
        self.assertEqual(parameters.fixed_reason({"type": "derived"}), "derived")

    def test_complete_range_is_not_fixed(self):
        self.assertIsNone(parameters.fixed_reason({"type": "continuous", "min": 0, "max": 1}))

    def test_build_space_marks_and_records(self):
        space = parameters.build_space({"parameters": [
            {"id": "A", "type": "continuous", "min": 0, "max": 1},
            {"id": "B", "type": "continuous", "min": 0},
            {"id": "C", "type": "derived", "expression": "A*2"},
            {"id": "D", "type": "discrete", "values": []},
        ]})
        by_name = {v["name"]: v for v in space.variables}
        self.assertFalse(by_name["A"]["fixed"])
        self.assertEqual(by_name["B"]["fixed_reason"], "no range")
        self.assertEqual(by_name["C"]["fixed_reason"], "derived")
        self.assertEqual(by_name["D"]["fixed_reason"], "no values")
        self.assertEqual(parameters.sampled_names(space), ["A"])

    def test_sampling_holds_fixed_parameters(self):
        space = parameters.build_space({"parameters": [
            {"id": "A", "type": "continuous", "min": 0, "max": 1},
            {"id": "B", "type": "continuous", "min": 0, "value": 3.5},
        ]})
        rows = parameters.sample_lhs(space, 4, seed=1)
        self.assertTrue(all(row["B"] == 3.5 for row in rows))
        self.assertEqual(len({row["A"] for row in rows}), 4)


class TestController(unittest.TestCase):
    def study(self):
        return [
            {"id": "A", "binding": {"kind": "property", "object": "O", "property": "P"},
             "type": "continuous", "min": 0, "max": 1, "active": True},
            {"id": "B", "binding": {"kind": "property", "object": "O", "property": "Q"},
             "type": "continuous", "min": 0, "active": True},
        ]

    def test_from_study_derives_fixed(self):
        controller = model.ParametersController()
        controller.from_study(self.study())
        rows = {row.name: row for row in controller.rows}
        self.assertFalse(rows["A"].fixed)
        self.assertTrue(rows["B"].fixed)
        self.assertEqual(rows["B"].fixed_reason, "no range")

    def test_no_set_fixed_control(self):
        self.assertFalse(hasattr(model.ParametersController, "set_fixed"))

    def test_roundtrip_records_reason(self):
        controller = model.ParametersController()
        controller.from_study(self.study())
        study = controller.to_study()
        by_name = {item["id"]: item for item in study}
        self.assertTrue(by_name["B"]["fixed"])
        self.assertEqual(by_name["B"]["fixed_reason"], "no range")
        reloaded = model.ParametersController()
        reloaded.from_study(study)
        self.assertEqual(reloaded.get("B").fixed_reason, "no range")

    def test_deletion_is_remembered(self):
        controller = model.ParametersController()
        controller.from_study(self.study())
        controller.remove("A")
        controller.removed.add("A")
        self.assertIsNone(controller.get("A"))
        controller.from_study(self.study())
        controller.removed.clear()


class TestFailureSummary(unittest.TestCase):
    def test_summary_prints_code_and_message(self):
        summary = {"failed": 1, "variants": [{
            "run_id": 1, "status": "failed", "failure_code": "SOLVER_ERROR",
            "message": "ccx exited 3", "result_path": "/tmp/run/result.json"}]}
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            run_study._print_failure_summary(summary)
        text = buffer.getvalue()
        self.assertIn("failures: 1", text)
        self.assertIn("id=1", text)
        self.assertIn("code=SOLVER_ERROR", text)
        self.assertIn("ccx exited 3", text)
        self.assertIn("/tmp/run/result.json", text)

    def test_summary_names_the_parameter_and_binding_kind(self):
        import tempfile
        summary = {"failed": 1, "variants": [{
            "run_id": 1, "status": "failed", "failure_code": "UNKNOWN",
            "parameters": {"Bamboo_OD": 40.0},
            "message": "parameter 'Bamboo_OD' binding kind 'constraint' is invalid",
            "result_path": "/tmp/run/result.json"}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            path.write_text(json.dumps({"parameters": [
                {"id": "Bamboo_OD", "binding": {"kind": "constraint", "sketch": "S"}}]}))
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                run_study._print_failure_summary(summary, str(path))
        text = buffer.getvalue()
        self.assertIn("Bamboo_OD(constraint)", text)
        self.assertIn("binding kind 'constraint'", text)

    def test_no_summary_when_clean(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            run_study._print_failure_summary({"failed": 0, "variants": []})
        self.assertEqual(buffer.getvalue(), "")

    def test_unknown_code_is_named(self):
        summary = {"failed": 1, "variants": [{
            "run_id": 7, "status": "failed", "failure_code": None,
            "message": "", "result_path": "/tmp/x/result.json"}]}
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            run_study._print_failure_summary(summary)
        self.assertIn("code=UNKNOWN", buffer.getvalue())
        self.assertIn("no message recorded", buffer.getvalue())


class TestSampledCheck(unittest.TestCase):
    def test_zero_sampled_is_rejected(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            path.write_text(json.dumps({"parameters": [
                {"id": "B", "type": "continuous", "min": 0},
                {"id": "C", "type": "derived", "expression": "1"},
            ]}))
            message = run_study._sampled_parameter_check(str(path))
        self.assertIn("no sampled parameters", message)
        self.assertIn("B (no range)", message)

    def test_mixed_study_passes(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            path.write_text(json.dumps({"parameters": [
                {"id": "A", "type": "continuous", "min": 0, "max": 1},
                {"id": "B", "type": "continuous", "min": 0},
            ]}))
            self.assertIsNone(run_study._sampled_parameter_check(str(path)))


class TestBindings(unittest.TestCase):
    def test_constraint_index_is_accepted(self):
        from OptiFEM.core import document
        ref = document.binding_ref({"kind": "constraint", "sketch": "Sketch",
                                    "constraint_index": 3}, "Bamboo_OD")
        self.assertEqual((ref.kind, ref.object, ref.index),
                         ("sketch_constraint", "Sketch", 3))

    def test_legacy_index_and_constraint_keys_are_accepted(self):
        from OptiFEM.core import document
        for key in ("index", "constraint"):
            ref = document.binding_ref({"kind": "constraint", "sketch": "S", key: 2}, "P")
            self.assertEqual(ref.index, 2)

    def test_missing_key_is_a_p010_message(self):
        from OptiFEM.core import document
        with self.assertRaises(ValueError) as caught:
            document.binding_ref({"kind": "constraint", "sketch": "S"}, "Bamboo_OD")
        text = str(caught.exception)
        self.assertIn("P010", text)
        self.assertIn("Bamboo_OD", text)
        self.assertIn("constraint_index", text)
        self.assertIn("sketch", text)

    def test_launch_check_names_the_parameter(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            path.write_text(json.dumps({"parameters": [
                {"id": "Bamboo_Wall_Thickness", "type": "continuous", "min": 1, "max": 3,
                 "binding": {"kind": "constraint", "sketch": "Sketch001"}}]}))
            message = run_study._binding_check(str(path))
        self.assertIn("P010", message)
        self.assertIn("Bamboo_Wall_Thickness", message)

    def test_valid_binding_passes_the_check(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            path.write_text(json.dumps({"parameters": [
                {"id": "A", "type": "continuous", "min": 1, "max": 3,
                 "binding": {"kind": "constraint", "sketch": "S", "constraint_index": 1}}]}))
            self.assertIsNone(run_study._binding_check(str(path)))


def qt_binding():
    for name in ("PySide2", "PySide6"):
        try:
            module = __import__(name, fromlist=["QtWidgets", "QtCore"])
            return module.QtWidgets, module.QtCore
        except Exception:
            continue
    return None


@unittest.skipUnless(qt_binding(), "PySide2/PySide6 not available for offscreen UI tests")
class TestPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.QtWidgets, cls.QtCore = qt_binding() or (None, None)
        cls.app = cls.QtWidgets.QApplication.instance() or cls.QtWidgets.QApplication([])

    def test_no_fixed_column(self):
        from OptiFEM.ui import panels
        self.assertNotIn("Fixed", panels.ParametersPanel.COLUMNS)
        self.assertEqual(panels.ParametersPanel.COLUMNS[-1], "Value")

    def test_autofill_runs_once_and_respects_deletion(self):
        from OptiFEM.ui import panels
        controller = model.ParametersController()
        panel = panels.ParametersPanel(controller, None)
        controller.from_study([
            {"id": "A", "binding": {"kind": "property", "object": "O", "property": "P"},
             "type": "continuous", "min": 0, "max": 1},
            {"id": "B", "binding": {"kind": "property", "object": "O", "property": "Q"},
             "type": "continuous", "min": 0, "max": 2},
        ])
        panel.refresh()
        self.assertEqual(panel.table.rowCount(), 2)
        controller.remove("A")
        panel.refresh()
        self.assertEqual(panel.table.rowCount(), 1)
        # A refresh/panel rebuild must not resurrect the deleted row.
        panel.autopopulate(force=False)
        panel.refresh()
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertIsNone(controller.get("A"))

    def test_auto_fixed_reason_visible_without_toggle(self):
        from OptiFEM.ui import panels
        controller = model.ParametersController()
        controller.from_study([
            {"id": "B", "binding": {"kind": "property", "object": "O", "property": "Q"},
             "type": "continuous", "min": 0},
        ])
        panel = panels.ParametersPanel(controller, None)
        panel.refresh()
        self.assertEqual(panel.table.columnCount(), len(panels.ParametersPanel.COLUMNS))
        self.assertIn("no range", panel.table.item(0, 2).text())
        headers = [panel.table.horizontalHeaderItem(i).text()
                   for i in range(panel.table.columnCount())]
        self.assertNotIn("Fixed", headers)
        # Active is still the only user control on the row.
        item = panel.table.item(0, headers.index("Active"))
        self.assertTrue(item.flags() & self.QtCore.Qt.ItemIsUserCheckable)
        self.assertFalse(item.flags() & self.QtCore.Qt.ItemIsEditable)


if __name__ == "__main__":
    unittest.main(verbosity=2)
