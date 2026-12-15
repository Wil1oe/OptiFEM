"""T-200: Save study merges widget values into the file on disk."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import study as study_mod  # noqa: E402
from OptiFEM.core import study_save  # noqa: E402


class State:
    name = "ring"
    base_document = "model.FCStd"
    seed = 7

    def resolved_working_dir(self):
        return "/tmp/run"


def base_study(path):
    data = study_mod.empty_study("ring", "model.FCStd")
    data["parameters"] = [
        {"id": "Bamboo_OD", "label": "Bamboo OD", "type": "continuous",
         "unit": "mm", "min": 2, "max": 60, "value": 45.0,
         "binding": {"kind": "constraint", "sketch": "Sketch.1",
                     "constraint": "Datum"},
         "vendor_note": "keep me"},
        {"id": "Bamboo_Wall_Thickness", "label": "Wall", "type": "continuous",
         "unit": "mm", "min": 1, "max": 30, "value": 15.0,
         "binding": {"kind": "constraint", "sketch": "Sketch.3",
                     "constraint": "Datum"}},
    ]
    data["optimization"] = {"limits": {"max_stress_mpa": 1.5},
                            "selection": {"n": 96}}
    data["couplings"] = [{"a": "Bamboo_OD", "b": "Bamboo_Wall_Thickness"}]
    data["materials_file"] = "my-materials.csv"
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


class MergeSave(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="study-save-"))
        self.path = self.tmp / "study.json"
        self.original = base_study(self.path)

    def rows(self, od=50.0, wall=15.0):
        return [
            {"id": "Bamboo_OD", "label": "Bamboo OD", "type": "continuous",
             "unit": "mm", "min": 2, "max": 60, "value": od,
             "binding": {"kind": "constraint", "sketch": "Sketch.1",
                         "constraint": "Datum"}},
            {"id": "Bamboo_Wall_Thickness", "label": "Wall",
             "type": "continuous", "unit": "mm", "min": 1, "max": 30,
             "value": wall,
             "binding": {"kind": "constraint", "sketch": "Sketch.3",
                         "constraint": "Datum"}},
        ]

    def save(self, rows=None, **kwargs):
        return study_save.save_merged(self.path, State(),
                                      self.rows() if rows is None else rows,
                                      **kwargs)

    def test_every_row_value_is_written(self):
        result = self.save()
        data = json.loads(self.path.read_text())
        self.assertEqual([p.get("value") for p in data["parameters"]],
                         [50.0, 15.0])
        self.assertEqual(result["written"], ["Bamboo_OD",
                                            "Bamboo_Wall_Thickness"])

    def test_blank_value_keeps_the_file_value(self):
        rows = self.rows()
        rows[0]["value"] = ""
        rows[1]["value"] = None
        result = self.save(rows)
        data = json.loads(self.path.read_text())
        self.assertEqual(data["parameters"][0]["value"], 45.0)
        self.assertEqual(data["parameters"][1]["value"], 15.0)
        self.assertEqual(len(result["skipped"]), 2)
        self.assertTrue(all("kept file value" in item
                            for item in result["skipped"]))

    def test_fixed_rows_are_skipped_and_keep_file_value(self):
        rows = self.rows(od=999.0)
        rows[0]["fixed"] = True
        rows[0]["fixed_reason"] = "explicit"
        before = json.loads(self.path.read_text())["parameters"][0]
        result = self.save(rows)
        data = json.loads(self.path.read_text())
        self.assertEqual(data["parameters"][0], before)
        self.assertEqual(result["skipped_fixed"], ["Bamboo_OD"])
        self.assertEqual(result["written"], ["Bamboo_Wall_Thickness"])

    def test_mixed_counts_are_reported(self):
        rows = self.rows()
        rows[0]["fixed"] = True
        rows[1]["value"] = ""
        result = self.save(rows)
        self.assertEqual(result["written"], [])
        self.assertEqual(result["skipped_fixed"], ["Bamboo_OD"])
        self.assertEqual(result["skipped_blank"], ["Bamboo_Wall_Thickness"])
        data = json.loads(self.path.read_text())
        self.assertEqual([p["value"] for p in data["parameters"]],
                         [45.0, 15.0])

    def test_fixed_without_a_value_creates_nothing(self):
        data = json.loads(self.path.read_text())
        data["parameters"][0].pop("value", None)
        self.path.write_text(json.dumps(data, indent=2) + "\n")
        rows = self.rows(od=60.0)
        rows[0]["fixed"] = True
        with mock.patch.object(study_save, "verify",
                               wraps=study_save.verify) as spy:
            self.save(rows)
        self.assertTrue(spy.called)
        saved = json.loads(self.path.read_text())
        self.assertNotIn("value", saved["parameters"][0])
        self.assertEqual(saved["parameters"][1]["value"], 15.0)

    def test_log_names_each_fixed_parameter(self):
        rows = self.rows()
        rows[0]["fixed"] = True
        result = self.save(rows)
        text = Path(result["log"]).read_text()
        self.assertIn("skipped_fixed=Bamboo_OD", text)
        self.assertIn("Bamboo_OD: fixed; not written", text)
        self.assertIn("written=Bamboo_Wall_Thickness", text)

    def test_preview_marks_fixed_rows_disabled(self):
        from OptiFEM.core import apply_optimum
        study = json.loads(self.path.read_text())
        study["parameters"][0]["fixed"] = True
        optimization = {"chosen": {"values": {"Bamboo_OD": 60.0,
                                             "Bamboo_Wall_Thickness": 10.0}}}
        rows = apply_optimum.preview(study, optimization)
        fixed = [row for row in rows if row["parameter"] == "Bamboo_OD"][0]
        variable = [row for row in rows
                    if row["parameter"] == "Bamboo_Wall_Thickness"][0]
        self.assertFalse(fixed["enabled"])
        self.assertEqual(fixed["reason"], "fixed")
        self.assertTrue(variable["enabled"])
        self.assertIsNone(variable["reason"])

    def test_unknown_fields_and_other_blocks_survive(self):
        self.save()
        data = json.loads(self.path.read_text())
        self.assertEqual(data["parameters"][0]["vendor_note"], "keep me")
        self.assertEqual(data["optimization"],
                         {"limits": {"max_stress_mpa": 1.5},
                          "selection": {"n": 96}})
        self.assertEqual(data["couplings"],
                         [{"a": "Bamboo_OD", "b": "Bamboo_Wall_Thickness"}])
        self.assertEqual(data["materials_file"], "my-materials.csv")
        self.assertIn("bolts", data)
        self.assertEqual(set(self.original) - set(data), set())

    def test_names_and_seed_are_updated(self):
        self.save()
        data = json.loads(self.path.read_text())
        self.assertEqual(data["name"], "ring")
        self.assertEqual(data["ui"]["seed"], 7)
        self.assertEqual(data["ui"]["working_dir"], "/tmp/run")

    def test_write_failure_rolls_back(self):
        before = self.path.read_bytes()
        with mock.patch.object(study_save, "_atomic_write",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(self.path.read_bytes(), before)

    def test_verification_mismatch_rolls_back_and_names_the_field(self):
        before = self.path.read_bytes()

        def mismatch(path, expected):
            raise study_save.SaveVerificationError(
                "save verification failed: parameters[0].value")

        with mock.patch.object(study_save, "verify", side_effect=mismatch):
            with self.assertRaises(study_save.SaveVerificationError) as ctx:
                self.save()
        self.assertIn("save verification failed: parameters[0].value",
                      str(ctx.exception))
        self.assertEqual(self.path.read_bytes(), before)

    def test_log_records_written_and_skipped(self):
        rows = self.rows()
        rows[0]["value"] = ""
        result = self.save(rows)
        self.assertTrue(result["log"])
        text = Path(result["log"]).read_text()
        self.assertIn("written=Bamboo_Wall_Thickness", text)
        self.assertIn("Bamboo_OD: blank value; kept file value", text)

    def test_new_file_uses_the_empty_study_shape(self):
        target = self.tmp / "fresh" / "study.json"
        result = study_save.save_merged(target, State(), self.rows())
        data = json.loads(target.read_text())
        self.assertEqual(data["parameters"][0]["value"], 50.0)
        for key in ("loads", "bolts", "contacts", "constraints", "objective",
                    "solver", "output", "optimization"):
            self.assertIn(key, data)
        self.assertEqual(result["path"], str(target))


if __name__ == "__main__":
    unittest.main(verbosity=2)
