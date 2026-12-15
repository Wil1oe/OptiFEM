#!/usr/bin/env python3
"""SPEC 5.1 study model: save/load, version refusal, nested preservation."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import study as study_mod  # noqa: E402


def populated_study():
    data = study_mod.empty_study("wing_joint", "model.FCStd", "materials.csv")
    data["parameters"] = [
        {"id": "elbow_wall", "label": "Elbow wall",
         "binding": {"kind": "spreadsheet", "object": "Parameters", "cell": "B2",
                     "alias": "elbow_wall"},
         "type": "discrete", "values": [6, 8, 10, 12], "unit": "mm",
         "active": True, "group": "aluminium"},
        {"id": "taper", "binding": {"kind": "constraint", "sketch": "Sketch",
                                    "constraint_index": 3},
         "type": "continuous", "min": 0.1, "max": 0.4, "step": 0.05},
    ]
    data["parts"] = [
        {"name": "elbow", "role": "structure", "material": "5083-H116",
         "mesh": {"size": 4.0, "order": 2,
                  "refine": [{"face": "bore_L", "size": 2.0}]},
         "material_axis": {"kind": "cylindrical", "axis": "beam_L", "origin": [0, 0, 0]}},
        {"name": "liner", "role": "liner", "material": "Bamboo_Moso"},
    ]
    data["loads"] = [{"name": "tip", "node_set": "LOAD", "dof": 3,
                      "magnitude": -1000, "total": True}]
    data["bolts"] = [{"name": "bolt_1", "part": "Bolt", "preload_N": 20200,
                      "pretension": {"node": 1000000, "surface": "BOLT_CUT"}}]
    data["contacts"] = {
        "pairs": [{"master": "Plate_Lower", "slave": "Plate_Upper",
                   "friction": 0.25, "type": "tie"}],
        "overrides": [{"pair": 0, "friction": 0.1}],
    }
    data["constraints"] = [{"node_set": "FIXED", "dof": [1, 2, 3]}]
    data["objective"] = {"kind": "max_stress", "limit": 120.0}
    data["solver"] = {"ccx": "2.21", "timeout_s": 3600}
    data["optimization"] = {"algorithm": "lhs", "samples": 32, "seed": 7}
    data["output"] = {"keep": ["job.inp", "job.dat"], "report": "S2-REPORT.md"}
    data["extra_tool_state"] = {"written_by": "test"}
    return data


class TestRoundtrip(unittest.TestCase):
    def test_empty_study_has_every_spec_field(self):
        data = study_mod.empty_study()
        for key in study_mod.REQUIRED_FIELDS:
            self.assertIn(key, data)
        self.assertEqual(data["schema"], "optifem/study/v1")
        self.assertEqual(data["units"], {"length": "mm", "force": "N",
                                         "stress": "MPa", "mass": "kg"})
        self.assertEqual(study_mod.validate(data), [])

    def test_save_load_is_lossless(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            data = populated_study()
            study_mod.save(path, data)
            loaded = study_mod.load(path)
        self.assertEqual(loaded, data)
        self.assertEqual(loaded["parameters"][0]["binding"]["alias"], "elbow_wall")
        self.assertEqual(loaded["parts"][0]["mesh"]["refine"][0]["size"], 2.0)
        self.assertEqual(loaded["contacts"]["overrides"][0]["friction"], 0.1)
        self.assertEqual(loaded["optimization"]["samples"], 32)
        self.assertEqual(loaded["extra_tool_state"]["written_by"], "test")

    def test_saved_file_is_sorted_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            study_mod.save(path, populated_study())
            text = path.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        self.assertLess(text.index('"base_document"'), text.index('"bolts"'))


class TestVersions(unittest.TestCase):
    def test_newer_schema_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            data = populated_study()
            data["schema"] = "optifem/study/v2"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(study_mod.StudyError) as caught:
                study_mod.load(path)
            self.assertIn("newer", str(caught.exception))

    def test_unknown_schema_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            data = populated_study()
            data["schema"] = "optifem/project/v1"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(study_mod.StudyError) as caught:
                study_mod.load(path)
            self.assertIn("unknown", str(caught.exception))

    def test_missing_schema_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            data = populated_study()
            data.pop("schema")
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(study_mod.StudyError) as caught:
                study_mod.load(path)
            self.assertIn("schema", str(caught.exception))

    def test_save_refuses_unsupported_schema(self):
        data = populated_study()
        data["schema"] = "optifem/study/v9"
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(study_mod.StudyError):
                study_mod.save(Path(tmp) / "study.json", data)


class TestMalformed(unittest.TestCase):
    def test_bad_json_reports_line_and_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            path.write_text('{"schema": "optifem/study/v1",}', encoding="utf-8")
            with self.assertRaises(study_mod.StudyError) as caught:
                study_mod.load(path)
            message = str(caught.exception)
        self.assertIn("not valid JSON", message)
        self.assertIn("line 1", message)
        self.assertIn("column", message)

    def test_missing_required_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study.json"
            data = populated_study()
            data.pop("bolts")
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(study_mod.StudyError) as caught:
                study_mod.load(path)
        self.assertIn("bolts", str(caught.exception))

    def test_bad_units_are_rejected(self):
        data = populated_study()
        data["units"]["stress"] = "GPa"
        problems = study_mod.validate(data)
        self.assertTrue(any("units.stress" in item for item in problems))


if __name__ == "__main__":
    unittest.main()
