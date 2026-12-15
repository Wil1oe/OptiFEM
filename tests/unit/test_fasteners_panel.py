"""T-255: the GUI entry for a bolt (gui/fasteners_panel.py): reads and writes one fastener
row of study.json and leaves everything else (including old placeholder rows) alone.
The Qt group box is exercised offscreen when a Qt binding is present."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import fasteners, study as study_mod  # noqa: E402
from OptiFEM.gui import fasteners_panel as panel  # noqa: E402

LEGACY = {"part": "Old", "preload_N": 1.0}


def base_study(**extra):
    data = study_mod.empty_study("t", "m.FCStd")
    data["parts"] = [{"name": "Plate", "material": "Steel"}, {"name": "Sleeve", "material": "Steel"},
                     {"name": "Bolt", "material": "Steel"}]
    data.update(extra)
    return data


def fields(**changes):
    row = dict(panel.DEFAULT_FIELDS)
    row.update({"enabled": True, "part": "Sleeve", "diameter": 12.0, "preload_value": 26500.0,
                "bearing_parts": ["Plate"]})
    row.update(changes)
    return row


class TestHelpers(unittest.TestCase):
    def test_no_fastener_reads_as_disabled_defaults(self):
        read = panel.read_fields(base_study(bolts=[LEGACY]))
        self.assertFalse(read["enabled"])
        self.assertEqual(read["mode"], "beam")

    def test_apply_adds_a_beam_fastener_and_keeps_legacy_rows(self):
        study = base_study(bolts=[LEGACY])
        out = panel.apply_fields(study, fields())
        self.assertEqual(study["bolts"], [LEGACY])                    # input untouched
        self.assertEqual(out["bolts"][0], LEGACY)
        row = out["bolts"][1]
        self.assertEqual((row["mode"], row["axis_of"], row["diameter"], row["preload_N"]),
                         ("beam", "Sleeve", 12.0, 26500.0))
        self.assertEqual(row["bearing_parts"], ["Plate"])
        self.assertEqual(len(fasteners.active_bolts(out)), 1)

    def test_roundtrip_through_read_fields(self):
        out = panel.apply_fields(base_study(), fields(preload_kind="torque_Nm",
                                                      preload_value=64.0, washer_diameter=24.0))
        read = panel.read_fields(out)
        self.assertTrue(read["enabled"])
        self.assertEqual((read["part"], read["preload_kind"], read["preload_value"],
                          read["washer_diameter"]), ("Sleeve", "torque_Nm", 64.0, 24.0))

    def test_changing_the_preload_kind_drops_the_old_one(self):
        study = panel.apply_fields(base_study(), fields())
        out = panel.apply_fields(study, fields(preload_kind="proof_fraction", preload_value=0.7,
                                               proof_MPa=450.0))
        row = out["bolts"][0]
        self.assertNotIn("preload_N", row)
        self.assertEqual((row["proof_fraction"], row["proof_MPa"]), (0.7, 450.0))

    def test_axis_and_position_set_by_hand_survive_an_edit(self):
        study = base_study(bolts=[{"name": "B1", "mode": "beam", "diameter": 10.0,
                                   "axis": [0, 0, -1], "position": [1, 2, 3],
                                   "preload_N": 100.0, "cut_at": 0.4}])
        out = panel.apply_fields(study, fields(diameter=10.0, part="", preload_value=200.0))
        row = out["bolts"][0]
        self.assertEqual((row["axis"], row["position"], row["cut_at"], row["name"]),
                         ([0, 0, -1], [1, 2, 3], 0.4, "B1"))
        self.assertNotIn("axis_of", row)
        self.assertEqual(row["preload_N"], 200.0)

    def test_solid_mode_uses_the_part_as_body(self):
        out = panel.apply_fields(base_study(), fields(mode="solid", part="Bolt", bearing_parts=[]))
        row = out["bolts"][0]
        self.assertEqual((row["mode"], row["part"]), ("solid", "Bolt"))
        self.assertNotIn("bearing_parts", row)

    def test_disabling_removes_only_the_fastener_row(self):
        study = panel.apply_fields(base_study(bolts=[LEGACY]), fields())
        out = panel.apply_fields(study, fields(enabled=False))
        self.assertEqual(out["bolts"], [LEGACY])

    def test_disabled_without_a_fastener_leaves_the_study_unchanged(self):
        study = base_study()
        self.assertEqual(panel.apply_fields(study, fields(enabled=False)), study)

    def test_invalid_fields_are_refused_with_the_code(self):
        for bad in (fields(preload_value=0.0), fields(part=""), fields(diameter=0.0),
                    fields(mode="solid", part="Missing"),
                    fields(preload_kind="proof_fraction", preload_value=0.7, proof_MPa=0.0)):
            message = panel.validate_fields(bad, base_study())
            self.assertIn("F001", message)
            with self.assertRaises(ValueError):
                panel.apply_fields(base_study(), bad)

    def test_write_fields_merges_into_the_file(self):
        tmp = Path(tempfile.mkdtemp(prefix="t255-panel-"))
        path = tmp / "study.json"
        data = base_study()
        data["extra"] = {"keep": True}
        path.write_text(json.dumps(data))
        panel.write_fields(path, fields())
        saved = json.loads(path.read_text())
        self.assertEqual(saved["extra"], {"keep": True})
        self.assertEqual(saved["bolts"][0]["preload_N"], 26500.0)
        self.assertEqual(study_mod.load(path)["bolts"][0]["axis_of"], "Sleeve")

    def test_summary_states_the_closed_form_numbers(self):
        text = panel.summary(panel.apply_fields(base_study(), fields(diameter=10.0,
                                                                     preload_value=20200.0,
                                                                     washer_diameter=20.0)))
        self.assertIn("20200 N", text)
        self.assertIn("257 MPa", text)
        self.assertEqual(panel.summary(base_study()), "No bolt pretension in this study.")


def _qt():
    for module in ("PySide6", "PySide2"):
        try:
            package = __import__(module, fromlist=["QtCore", "QtWidgets"])
            return package.QtCore, package.QtWidgets
        except Exception:
            continue
    return None, None


QtCore, QtWidgets = _qt()


@unittest.skipUnless(QtWidgets, "no Qt binding")
class TestGroupBox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def make(self, study):
        tmp = Path(tempfile.mkdtemp(prefix="t255-box-"))
        path = tmp / "study.json"
        path.write_text(json.dumps(study))

        class Owner:
            def study(self):
                return json.loads(path.read_text())
        owner = Owner()
        return panel.build_group(QtCore, QtWidgets, owner), path

    def test_load_edit_save(self):
        group, path = self.make(base_study())
        group.load(json.loads(path.read_text()))
        self.assertFalse(group.box.isChecked())
        self.assertEqual(group.part_combo.count(), 3)
        group.box.setChecked(True)
        group.part_combo.setCurrentIndex(group.part_combo.findData("Sleeve"))
        group.diameter_spin.setValue(12.0)
        group.value_spin.setValue(26500.0)
        group.bearing_edit.setText("Plate")
        self.assertEqual(group.save(path), "")
        row = json.loads(path.read_text())["bolts"][0]
        self.assertEqual((row["axis_of"], row["diameter"], row["preload_N"], row["bearing_parts"]),
                         ("Sleeve", 12.0, 26500.0, ["Plate"]))
        again, _ = self.make(json.loads(path.read_text()))
        again.load(json.loads(path.read_text()))
        self.assertTrue(again.box.isChecked())
        self.assertEqual(again.value_spin.value(), 26500.0)
        self.assertIn("26500 N", again.info_label.text())

    def test_invalid_entry_is_not_written(self):
        group, path = self.make(base_study())
        group.load(json.loads(path.read_text()))
        group.box.setChecked(True)
        group.value_spin.setValue(0.0)
        self.assertIn("F001", group.save(path))
        self.assertEqual(json.loads(path.read_text())["bolts"], [])

    def test_untouched_panel_leaves_the_file_alone(self):
        group, path = self.make(base_study())
        before = path.read_text()
        group.load(json.loads(before))
        self.assertEqual(group.save(path), "")
        self.assertEqual(json.loads(path.read_text()), json.loads(before))


if __name__ == "__main__":
    unittest.main()
