"""T-218: fixed parameters unticked by default in Apply optimum, and the
Apply / Restore dialogs sized to their parameter table."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import apply_optimum  # noqa: E402
from OptiFEM.ui import table_sizing  # noqa: E402



def _qt_available():
    # Local copy: importing tests.unit.test_restore_history here would bind
    # its OptiFEM modules before discovery purges them, splitting
    # ApplyError identity for test_restore_original.
    for name in ("PySide6", "PySide2"):
        try:
            __import__(name + ".QtWidgets")
            return True
        except Exception:
            continue
    return False


FIXED = ("FuzzyTolerance", "Length", "Pad001.FuzzyTolerance", "Pad001.Length")
VARIABLE = ("Bamboo_OD", "Bamboo_Wall_Thickness")


def operator_study():
    """Same shape as optifem-test-study: 4 fixed + 2 variable parameters."""
    parameters = []
    for name in FIXED:
        parameters.append({"id": name, "type": "continuous", "fixed": True,
                           "unit": "mm",
                           "binding": {"kind": "property", "object": "Body",
                                       "property": name.replace(".", "_")}})
    parameters.append({"id": "Bamboo_OD", "type": "continuous", "min": 30,
                       "max": 70, "unit": "mm", "value": 50.0,
                       "binding": {"kind": "property", "object": "Body",
                                   "property": "OD"}})
    parameters.append({"id": "Bamboo_Wall_Thickness", "type": "continuous",
                       "min": 2, "max": 15, "unit": "mm", "value": 10.0,
                       "binding": {"kind": "property", "object": "Body",
                                   "property": "Wall"}})
    return {
        "schema": "optifem/study/v1", "name": "bamboo",
        "base_document": "model.FCStd",
        "units": {"length": "mm", "force": "N", "stress": "MPa", "mass": "kg"},
        "parameters": parameters, "parts": [],
        "materials_file": "materials.csv", "loads": [], "bolts": [],
        "contacts": {"pairs": [], "overrides": []}, "constraints": [],
        "objective": {}, "solver": {}, "optimization": {}, "output": {},
    }


def operator_optimization(study_path=None):
    values = {name: None for name in FIXED}
    values.update({"Bamboo_OD": 53.31, "Bamboo_Wall_Thickness": 5.18})
    data = {"schema": "optifem/optimization/v1", "status": "passed",
            "chosen": {"id": "opt-218", "values": values}}
    if study_path is not None:
        data["study"] = str(study_path)
        data["study_sha256"] = apply_optimum.sha256_file(study_path)
    return data


class TestPreviewDefaultSelection(unittest.TestCase):
    def test_fixed_rows_unselected_variable_selected(self):
        rows = apply_optimum.preview(operator_study(), operator_optimization())
        by_id = {row["parameter"]: row for row in rows}
        self.assertEqual(len(rows), 6)
        for name in FIXED:
            self.assertTrue(by_id[name]["fixed"])
            self.assertFalse(by_id[name]["selected"], name)
            self.assertFalse(by_id[name]["enabled"])
            self.assertEqual(by_id[name]["reason"], "fixed")
        for name in VARIABLE:
            self.assertFalse(by_id[name]["fixed"])
            self.assertTrue(by_id[name]["selected"], name)

    def test_path_rows_stay_selected(self):
        study = operator_study()
        study["solver"] = {"tolerance": 1e-6}
        optimization = operator_optimization()
        optimization["chosen"]["values"]["solver.tolerance"] = 1e-7
        rows = apply_optimum.preview(study, optimization)
        path = [row for row in rows if row["parameter"] == "solver.tolerance"]
        self.assertEqual(path[0]["kind"], "path")
        self.assertTrue(path[0]["selected"])

    def test_explicit_selection_wins(self):
        rows = apply_optimum.preview(operator_study(), operator_optimization(),
                                     selected=["Length", "Bamboo_OD"])
        chosen = sorted(row["parameter"] for row in rows if row["selected"])
        self.assertEqual(chosen, ["Bamboo_OD", "Length"])


class TestTickedFixedRowIsRefused(unittest.TestCase):
    """T-201 rule: fixed parameters are never written. A ticked fixed row is
    refused with its name (never silently dropped) and nothing is written."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apply-fit-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.study_path = self.tmp / "study.json"
        self.study_path.write_text(json.dumps(operator_study(), indent=2) + "\n")
        self.optimization = operator_optimization(self.study_path)

    def apply(self, rows):
        return apply_optimum.apply(self.study_path, self.optimization,
                                   rows=rows, appdata=self.tmp / "appdata",
                                   backup_directory=self.tmp / "backups")

    def test_default_rows_apply_only_variables(self):
        rows = apply_optimum.preview(json.loads(self.study_path.read_text()),
                                     self.optimization)
        result = self.apply(rows)
        names = sorted(row["parameter"] for row in result["parameters"])
        self.assertEqual(names, sorted(VARIABLE))
        values = {item["id"]: item.get("value") for item in
                  json.loads(self.study_path.read_text())["parameters"]}
        self.assertEqual(values["Bamboo_OD"], 53.31)
        for name in FIXED:
            self.assertIsNone(values[name])

    def test_ticked_fixed_row_refused_with_name(self):
        before = self.study_path.read_bytes()
        rows = apply_optimum.preview(json.loads(self.study_path.read_text()),
                                     self.optimization)
        for row in rows:
            if row["parameter"] == "Length":
                row["selected"] = True
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply(rows)
        self.assertIn("Length is fixed; cannot apply", str(ctx.exception))
        self.assertIn("untick it", str(ctx.exception))
        self.assertEqual(self.study_path.read_bytes(), before)


class TestFitSize(unittest.TestCase):
    def test_six_rows_fit_every_column_and_row(self):
        columns = [40, 190, 70, 70, 70, 40]
        rows = [30] * 6
        size = table_sizing.fit_size(
            columns, rows, vertical_header_width=20, header_height=28,
            frame=1, scrollbar=15, extra_width=20, extra_height=90,
            available=(1920, 1080))
        self.assertGreaterEqual(size["width"], sum(columns) + 20 + 15)
        self.assertGreaterEqual(size["table_width"], sum(columns) + 20 + 15)
        self.assertGreaterEqual(size["height"], sum(rows) + 28 + 90)
        self.assertGreaterEqual(size["table_height"], sum(rows) + 28)
        self.assertFalse(size["capped_w"] or size["capped_h"])

    def test_sixty_rows_capped_by_available_geometry(self):
        size = table_sizing.fit_size(
            [40, 600, 200, 200, 200, 40], [30] * 60, vertical_header_width=30,
            header_height=28, extra_height=90, available=(800, 600))
        self.assertLessEqual(size["width"], 800 * 0.9)
        self.assertLessEqual(size["height"], 600 * 0.9)
        self.assertTrue(size["capped_w"])
        self.assertTrue(size["capped_h"])

    def test_one_row_gets_minimum_width(self):
        size = table_sizing.fit_size([20, 40], [25])
        self.assertEqual(size["width"], table_sizing.MIN_WIDTH)


@unittest.skipUnless(_qt_available(), "Qt bindings not available (host); "
                     "runs in the snap --unit/--all")
class TestDialogsOffscreen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtCore, QtWidgets
        except Exception:
            from PySide2 import QtCore, QtWidgets
        cls.QtCore = QtCore
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def build_apply(self):
        from OptiFEM.ui import apply_optimum_dialog
        rows = apply_optimum.preview(operator_study(), operator_optimization())
        built = apply_optimum_dialog.build(None, rows)
        self.addCleanup(built["dialog"].deleteLater)
        return rows, built

    def test_initial_check_states_and_marking(self):
        from OptiFEM.ui import apply_optimum_dialog
        rows, built = self.build_apply()
        table = built["table"]
        Qt = self.QtCore.Qt
        for index, row in enumerate(rows):
            state = table.item(index, 0).checkState()
            name = table.item(index, 1).text()
            flags = table.item(index, 0).flags()
            self.assertTrue(flags & Qt.ItemIsUserCheckable)
            self.assertTrue(flags & Qt.ItemIsEnabled)
            if row["parameter"] in FIXED:
                self.assertEqual(state, Qt.Unchecked)
                self.assertEqual(name, row["parameter"] + " (fixed)")
                self.assertTrue(table.item(index, 1).toolTip())
            else:
                self.assertEqual(state, Qt.Checked)
                self.assertEqual(name, row["parameter"])
        self.assertIsNotNone(built["fixed_note"])
        self.assertEqual(built["fixed_note"].text(),
                         apply_optimum_dialog.FIXED_NOTE)

    def test_no_fixed_note_without_fixed_rows(self):
        from OptiFEM.ui import apply_optimum_dialog
        study = operator_study()
        for item in study["parameters"]:
            item.pop("fixed", None)
        rows = apply_optimum.preview(study, operator_optimization())
        built = apply_optimum_dialog.build(None, rows)
        self.addCleanup(built["dialog"].deleteLater)
        self.assertIsNone(built["fixed_note"])

    def test_ticking_fixed_row_is_kept_and_refused(self):
        from OptiFEM.ui import apply_optimum_dialog
        rows, built = self.build_apply()
        table = built["table"]
        index = [row["parameter"] for row in rows].index("Length")
        table.item(index, 0).setCheckState(self.QtCore.Qt.Checked)
        chosen = apply_optimum_dialog.selected_rows(table, rows)
        self.assertEqual(len(chosen), len(rows))
        self.assertTrue(chosen[index]["selected"])
        problems = apply_optimum.validate_rows(operator_study(), chosen)
        self.assertTrue(any(item.startswith("Length is fixed")
                            for item in problems))

    def test_dialog_shows_all_columns_and_rows(self):
        _rows, built = self.build_apply()
        dialog, table = built["dialog"], built["table"]
        size = built["size"]
        metrics = size["metrics"]
        self.assertGreaterEqual(dialog.width(), sum(metrics["columns"]))
        self.assertGreaterEqual(size["table_height"], sum(metrics["rows"]))
        dialog.show()
        self.app.processEvents()
        self.addCleanup(dialog.hide)
        self.assertFalse(table.horizontalScrollBar().isVisible())
        self.assertFalse(table.verticalScrollBar().isVisible())
        self.assertTrue(table.horizontalHeader().stretchLastSection())

    def test_sixty_rows_capped_by_fake_screen(self):
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        dialog = QtWidgets.QDialog()
        self.addCleanup(dialog.deleteLater)
        layout = QtWidgets.QVBoxLayout(dialog)
        table = QtWidgets.QTableWidget(60, 6, dialog)
        for row in range(60):
            for column in range(6):
                table.setItem(row, column, QtWidgets.QTableWidgetItem(
                    "parameter_%02d_value_%d" % (row, column)))
        layout.addWidget(table)
        size = table_sizing.fit_dialog(dialog, table, available=(800, 600))
        self.assertLessEqual(dialog.width(), 720)
        self.assertLessEqual(dialog.height(), 540)
        self.assertTrue(size["capped_h"])

    def test_restore_dialog_uses_table_and_helper(self):
        from OptiFEM.ui import restore_dialog
        plan = {"undone": 2, "depth": 2, "first_applied_at": "T0",
                "optimum_id": "opt-218",
                "parameters": [
                    {"parameter": "Bamboo_OD", "current": 60.0,
                     "restored": 50.0, "unit": "mm"},
                    {"parameter": "Bamboo_Wall_Thickness", "current": 7.5,
                     "restored": 10.0, "unit": "mm"}],
                "document": {"status": "open", "name": "test_1"},
                "model_parameters": [
                    {"object": "Sketch", "property": "Constraint3",
                     "current": 60.0, "restored": 50.0}],
                "study_drift": True}
        built = restore_dialog.build(None, plan)
        dialog, table = built["dialog"], built["table"]
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(table.rowCount(), 3)
        self.assertEqual(table.item(0, 1).text(), "Bamboo_OD")
        self.assertEqual(table.item(0, 3).text(), "50")
        self.assertEqual(built["accept"].text(), "Restore anyway")
        self.assertTrue(built["cancel"].isDefault())
        self.assertIn("undo 2 applies since T0", built["intro"].text())
        self.assertIn("Your edits since the apply will be lost",
                      built["intro"].text())
        self.assertGreaterEqual(dialog.width(), sum(built["size"]["metrics"]
                                                    ["columns"]))
        dialog.show()
        self.app.processEvents()
        self.addCleanup(dialog.hide)
        self.assertFalse(table.horizontalScrollBar().isVisible())


if __name__ == "__main__":
    unittest.main()
