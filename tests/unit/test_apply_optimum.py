"""T-192: preview, guards, atomic apply, backups, restore, staleness."""

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import apply_optimum


def make_study(d1=20.0):
    return {
        "schema": "optifem/study/v1", "name": "joint",
        "base_document": "model.FCStd",
        "units": {"length": "mm", "force": "N", "stress": "MPa", "mass": "kg"},
        "parameters": [{"id": "d1", "name": "d1", "type": "continuous",
                        "min": 10, "max": 30, "unit": "mm", "value": d1,
                        "binding": {"kind": "property", "object": "Body",
                                    "property": "Length"}}],
        "parts": [], "materials_file": "materials.csv", "loads": [], "bolts": [],
        "contacts": {"pairs": [], "overrides": []}, "constraints": [],
        "objective": {}, "solver": {}, "optimization": {}, "output": {},
    }


def make_optimization(study_path, values=None, status="passed", digest=None):
    return {
        "schema": "optifem/optimization/v1", "status": status,
        "study": str(study_path), "chosen": {"id": "opt-1",
                                             "values": values or {"d1": 24.0}},
        "study_sha256": digest or apply_optimum.sha256_file(study_path),
        "fea": {"mesh": {"size_mm": 8.0, "order": 1}},
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apply-"))
        self.study_path = self.tmp / "study.json"
        self.study_path.write_text(json.dumps(make_study(), indent=2) + "\n")
        self.backups = self.tmp / "backups"
        self.optimization = make_optimization(self.study_path)

    def apply(self, **kwargs):
        options = dict(appdata=self.tmp / "appdata",
                       backup_directory=self.backups)
        options.update(kwargs)
        return apply_optimum.apply(self.study_path, self.optimization,
                                   **options)

    def reload(self):
        return json.loads(self.study_path.read_text())


class TestPreviewApply(Base):
    def test_preview_matches_written_file(self):
        rows = apply_optimum.preview(self.reload(), self.optimization)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["parameter"], "d1")
        self.assertEqual(row["current"], 20.0)
        self.assertEqual(row["optimum"], 24.0)
        self.assertEqual(row["delta"], 4.0)
        self.assertEqual(row["unit"], "mm")
        result = self.apply(rows=rows)
        self.assertEqual(self.reload()["parameters"][0]["value"], 24.0)
        self.assertTrue(Path(result["backup"]).is_file())
        marker = json.loads(Path(result["marker"]).read_text())
        self.assertEqual(marker["optimum_id"], "opt-1")
        self.assertEqual(marker["hash_after"], result["after"])

    def test_deselection_leaves_that_value(self):
        study = make_study()
        study["parameters"].append(
            {"id": "d2", "name": "d2", "type": "continuous",
             "min": 1, "max": 10, "unit": "mm", "value": 5.0,
             "binding": {"kind": "property", "object": "Body",
                         "property": "Width"}})
        self.study_path.write_text(json.dumps(study, indent=2) + "\n")
        self.optimization = make_optimization(
            self.study_path, values={"d1": 24.0, "d2": 7.0})
        rows = apply_optimum.preview(self.reload(), self.optimization)
        for row in rows:
            row["selected"] = row["parameter"] != "d2"
        self.apply(rows=rows)
        values = {item["id"]: item["value"]
                  for item in self.reload()["parameters"]}
        self.assertEqual(values["d1"], 24.0)
        self.assertEqual(values["d2"], 5.0)

    def test_atomic_failure_keeps_the_original(self):
        original = self.study_path.read_bytes()
        calls = {"n": 0}
        real = os.replace

        def replace(source, target):
            # T-215: backup + sidecar writes succeed, the study write fails.
            if Path(target).name == "study.json":
                calls["n"] += 1
                raise OSError("injected")
            return real(source, target)

        with mock.patch.object(apply_optimum.os, "replace", side_effect=replace):
            with self.assertRaises(apply_optimum.ApplyError) as ctx:
                self.apply()
        self.assertIn("nothing changed", str(ctx.exception))
        self.assertEqual(self.study_path.read_bytes(), original)

    def test_backup_rotation_keeps_ten(self):
        # T-215: rotation is per study key; legacy untagged backups and other
        # studies' backups are never pruned by this study's apply.
        self.backups.mkdir()
        key = apply_optimum.study_key(self.study_path)
        for index in range(12):
            (self.backups / ("study-%s-20260101T0000%02dZ.json"
                             % (key, index))).write_text(
                json.dumps(make_study(d1=index)))
            (self.backups / ("study-%s-20260101T0000%02dZ.json"
                             % ("0" * 12, index))).write_text("{}")
        (self.backups / "study-20260101T000000Z.json").write_text("{}")
        self.apply()
        mine = [p.name for p in apply_optimum.list_backups(self.backups, key)]
        self.assertEqual(len(mine), 10)
        self.assertNotIn("study-%s-20260101T000000Z.json" % key, mine)
        self.assertEqual(len(apply_optimum.list_backups(self.backups,
                                                        "0" * 12)), 12)
        self.assertTrue((self.backups / "study-20260101T000000Z.json").is_file())


class TestOperatorParameters(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apply-params-"))
        self.study_path = self.tmp / "study.json"
        self.study = {
            "schema": "optifem/study/v1", "name": "bamboo",
            "base_document": "model.FCStd",
            "units": {"length": "mm", "force": "N", "stress": "MPa",
                      "mass": "kg"},
            "parameters": [
                {"id": "Bamboo_OD", "label": "Outer diameter",
                 "type": "continuous", "min": 20, "max": 60, "unit": "mm",
                 "binding": {"kind": "property", "object": "Bamboo",
                             "property": "OuterDiameter"}},
                {"id": "Bamboo_wall_thickness", "label": "Wall thickness",
                 "type": "continuous", "min": 2, "max": 10, "unit": "mm",
                 "binding": {"kind": "property", "object": "Bamboo",
                             "property": "WallThickness"}},
            ],
            "parts": [], "materials_file": "materials.csv", "loads": [],
            "bolts": [], "contacts": {"pairs": [], "overrides": []},
            "constraints": [], "objective": {}, "solver": {},
            "optimization": {}, "output": {},
        }
        self.write()
        self.optimization = {
            "schema": "optifem/optimization/v1", "status": "passed",
            "study": str(self.study_path),
            "chosen": {"id": "opt-9", "values": {
                "Bamboo_OD": 42.0, "Bamboo_wall_thickness": 4.5}},
            "study_sha256": apply_optimum.sha256_file(self.study_path),
        }

    def write(self):
        self.study_path.write_text(json.dumps(self.study, indent=2) + "\n")

    def reload(self):
        return json.loads(self.study_path.read_text())

    def values(self):
        return {item["id"]: item.get("value")
                for item in self.reload()["parameters"]
                if isinstance(item, dict) and item.get("id")}

    def test_preview_apply_and_value_created(self):
        rows = apply_optimum.preview(self.study, self.optimization)
        by_id = {row["parameter"]: row for row in rows}
        self.assertTrue(by_id["Bamboo_OD"]["unset"])
        self.assertIsNone(by_id["Bamboo_OD"]["current"])
        self.assertTrue(by_id["Bamboo_OD"]["known"])
        self.assertEqual(by_id["Bamboo_OD"]["unit"], "mm")
        self.assertEqual(by_id["Bamboo_wall_thickness"]["unit"], "mm")
        result = apply_optimum.apply(
            self.study_path, self.optimization, rows=rows,
            appdata=self.tmp / "appdata",
            backup_directory=self.tmp / "backups")
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertEqual(self.values(), {"Bamboo_OD": 42.0,
                                         "Bamboo_wall_thickness": 4.5})
        self.assertTrue(all("value" in item
                            for item in self.reload()["parameters"]))

    def test_unknown_id_lists_known_ids(self):
        self.optimization["chosen"]["values"] = {"Bamboo_OD": 42.0,
                                                 "Bamboo_nope": 1.0}
        rows = apply_optimum.preview(self.study, self.optimization)
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            apply_optimum.apply(self.study_path, self.optimization, rows=rows,
                                backup_directory=self.tmp / "backups")
        self.assertIn("unknown parameter: Bamboo_nope", str(ctx.exception))
        self.assertIn("known ids:", str(ctx.exception))
        self.assertIn("Bamboo_OD", str(ctx.exception))
        self.assertNotIn("value", self.reload()["parameters"][0])

    def test_fixed_is_refused(self):
        self.study["parameters"][0]["fixed"] = True
        self.optimization["study_sha256"] = None
        self.write()
        self.optimization["study_sha256"] = apply_optimum.sha256_file(
            self.study_path)
        # T-218: fixed rows are unticked by default; tick it deliberately.
        rows = apply_optimum.preview(self.study, self.optimization,
                                     selected=["Bamboo_OD"])
        self.assertTrue(rows[0]["selected"])
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            apply_optimum.apply(self.study_path, self.optimization, rows=rows,
                                backup_directory=self.tmp / "backups")
        self.assertIn("Bamboo_OD is fixed", str(ctx.exception))

    def test_inactive_warns_but_applies(self):
        self.study["parameters"][0]["active"] = False
        self.write()
        self.optimization["study_sha256"] = apply_optimum.sha256_file(
            self.study_path)
        rows = apply_optimum.preview(self.study, self.optimization)
        self.assertFalse(rows[0]["active"])
        result = apply_optimum.apply(self.study_path, self.optimization,
                                     rows=rows,
                                     backup_directory=self.tmp / "backups")
        self.assertTrue(any("inactive" in warning
                            for warning in result["warnings"]))
        self.assertEqual(self.values()["Bamboo_OD"], 42.0)

    def test_duplicate_ids_are_refused(self):
        self.study["parameters"].append(dict(self.study["parameters"][0]))
        self.write()
        self.optimization["study_sha256"] = apply_optimum.sha256_file(
            self.study_path)
        rows = apply_optimum.preview(self.study, self.optimization)
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            apply_optimum.apply(self.study_path, self.optimization, rows=rows,
                                backup_directory=self.tmp / "backups")
        self.assertIn("duplicate parameter id: Bamboo_OD", str(ctx.exception))

    def test_non_dict_parameter_entry_warns(self):
        self.study["parameters"].append("broken")
        self.write()
        self.optimization["study_sha256"] = apply_optimum.sha256_file(
            self.study_path)
        rows = apply_optimum.preview(self.study, self.optimization)
        result = apply_optimum.apply(self.study_path, self.optimization,
                                     rows=rows,
                                     backup_directory=self.tmp / "backups")
        self.assertTrue(any("not an object" in warning
                            for warning in result["warnings"]))
        self.assertEqual(self.values()["Bamboo_OD"], 42.0)


class TestGuards(Base):
    def test_hash_mismatch_refuses(self):
        self.optimization["study_sha256"] = "0" * 64
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("hash", str(ctx.exception))

    def test_out_of_range_names_the_parameter(self):
        self.optimization = make_optimization(
            self.study_path, values={"d1": 40.0})
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("d1", str(ctx.exception))
        self.assertIn("above max", str(ctx.exception))

    def test_unknown_parameter_is_named(self):
        self.optimization = make_optimization(
            self.study_path, values={"nope": 1.0})
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("unknown parameter: nope", str(ctx.exception))

    def test_read_only_refuses(self):
        os.chmod(self.study_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        try:
            with self.assertRaises(apply_optimum.ApplyError) as ctx:
                self.apply()
            self.assertIn("read-only", str(ctx.exception))
        finally:
            os.chmod(self.study_path, stat.S_IRUSR | stat.S_IWUSR)


class TestRestoreStale(Base):
    def test_restore_round_trip_and_staleness(self):
        original = self.study_path.read_bytes()
        self.apply()
        self.assertTrue(apply_optimum.is_stale(self.study_path))
        result = apply_optimum.restore(self.study_path,
                                       backup_directory=self.backups)
        self.assertTrue(Path(result["restored"]).is_file())
        self.assertEqual(self.study_path.read_bytes(), original)
        self.assertFalse(apply_optimum.is_stale(self.study_path))

    def test_stale_false_without_marker(self):
        self.assertFalse(apply_optimum.is_stale(self.study_path))

    def test_no_runner_call(self):
        from OptiFEM.core import runner
        with mock.patch.object(runner, "run_batch",
                               side_effect=AssertionError("runner called")):
            self.apply()


class TestHandlerAcceptPath(Base):
    def handler(self):
        return apply_optimum.ApplyHandler(
            self.study_path, self.optimization, appdata=self.tmp / "appdata",
            backup_directory=self.backups)

    def drift(self):
        data = self.reload()
        data["material"] = {"yield_mpa": 250}
        self.study_path.write_text(json.dumps(data, indent=2) + "\n")

    def log_text(self):
        path = apply_optimum.log_path(self.tmp / "appdata")
        return path.read_text() if path.is_file() else ""

    def test_handler_success_writes_and_logs(self):
        rows = apply_optimum.preview(self.reload(), self.optimization)
        result = self.handler().submit(rows)
        self.assertEqual(self.reload()["parameters"][0]["value"], 24.0)
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertIn("applied", self.log_text())

    def test_handler_guard_failure_does_not_write(self):
        self.drift()
        before = self.study_path.read_bytes()
        rows = apply_optimum.preview(self.reload(), self.optimization)
        with self.assertRaises(apply_optimum.ApplyBlocked) as ctx:
            self.handler().submit(rows)
        self.assertTrue(ctx.exception.overridable)
        self.assertIn("study hash changed", str(ctx.exception))
        self.assertEqual(self.study_path.read_bytes(), before)
        self.assertIn("failed", self.log_text())

    def test_handler_override_writes_and_records(self):
        self.drift()
        rows = apply_optimum.preview(self.reload(), self.optimization)
        result = self.handler().submit(rows, override=True)
        self.assertEqual(self.reload()["parameters"][0]["value"], 24.0)
        marker = json.loads(Path(result["marker"]).read_text())
        self.assertTrue(marker["override"])
        self.assertTrue(any("study hash changed" in reason
                            for reason in marker["guard_reasons"]))

    def test_handler_catches_unexpected_errors(self):
        rows = apply_optimum.preview(self.reload(), self.optimization)
        with mock.patch.object(apply_optimum, "apply",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.handler().submit(rows)
        self.assertIn("failed", self.log_text())

    def test_verify_failure_is_an_error(self):
        rows = apply_optimum.preview(self.reload(), self.optimization)
        with mock.patch.object(apply_optimum, "set_path",
                               side_effect=lambda study, path, value, row=None: None):
            with self.assertRaises(apply_optimum.ApplyError) as ctx:
                self.handler().submit(rows)
        self.assertIn("nothing changed", str(ctx.exception))


class StubObj:
    def __init__(self, name, **props):
        self.Name = name
        self._props = dict(props)
        self.State = ""

    def get(self, key):
        return self._props.get(key)

    def set(self, key, value):
        self._props[key] = value


class StuckObj(StubObj):
    def set(self, key, value):
        return None


class StubSketch(StubObj):
    def __init__(self, name):
        super().__init__(name)
        self.datum = {}

    def setDatum(self, index, value):
        self.datum[index] = value

    def getDatum(self, index):
        return self.datum.get(index)


class StubSpreadsheet(StubObj):
    pass


class StubDoc:
    def __init__(self, objects, raise_recompute=False):
        self.Name = "stub-doc"
        self.Objects = list(objects)
        self.Modified = False
        self.saved = False
        self.recomputes = 0
        self.raise_recompute = raise_recompute

    def getObject(self, name):
        for obj in self.Objects:
            if getattr(obj, "Name", None) == name:
                return obj
        return None

    def recompute(self):
        self.recomputes += 1
        if self.raise_recompute:
            raise RuntimeError("recompute boom")
        self.Modified = True

    def save(self):
        self.saved = True
        self.Modified = False


class TestDocumentApply(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apply-doc-"))
        self.study_path = self.tmp / "study.json"
        self.study = make_study()
        self.study["parameters"] = [
            {"id": "Bamboo_OD", "name": "Bamboo_OD", "type": "continuous",
             "min": 2, "max": 20, "unit": "cm",
             "binding": {"kind": "property", "object": "Bamboo",
                         "property": "OuterDiameter"}},
            {"id": "Bamboo_wall_thickness", "name": "Bamboo_wall_thickness",
             "type": "continuous", "min": 1, "max": 10, "unit": "mm",
             "binding": {"kind": "spreadsheet", "object": "Params",
                         "alias": "wall"}},
        ]
        self.study_path.write_text(json.dumps(self.study, indent=2) + "\n")
        self.optimization = make_optimization(
            self.study_path, values={"Bamboo_OD": 4.2,
                                     "Bamboo_wall_thickness": 4.5})
        self.obj = StubObj("Bamboo", OuterDiameter=2.0)
        self.sheet = StubSpreadsheet("Params", wall=2.0)
        self.doc = StubDoc([self.obj, self.sheet])
        self.backups = self.tmp / "backups"

    def apply(self, doc=None, **kwargs):
        rows = apply_optimum.preview(self.study, self.optimization)
        return apply_optimum.apply(
            self.study_path, self.optimization, rows=rows,
            appdata=self.tmp / "appdata", backup_directory=self.backups,
            doc=self.doc if doc is None else doc, **kwargs)

    def test_property_set_readback_unit_and_no_save(self):
        result = self.apply()
        self.assertTrue(result["model"]["ok"], result["model"])
        self.assertAlmostEqual(self.obj.get("OuterDiameter"), 42.0, places=6)
        self.assertAlmostEqual(self.sheet.get("wall"), 4.5, places=6)
        self.assertTrue(self.doc.Modified)
        self.assertFalse(self.doc.saved)
        # One recompute for the apply; G-097 (T-249) adds one baseline
        # recompute of the unchanged model where FreeCAD's console is readable.
        baseline = result["geometry"].get("console_baseline") is not None
        self.assertEqual(self.doc.recomputes, 1 + int(baseline))
        records = {item["parameter"]: item
                   for item in result["model"]["parameters"]}
        self.assertEqual(records["Bamboo_OD"]["before"], 2.0)
        self.assertEqual(records["Bamboo_OD"]["after"], 42.0)

    def test_missing_object_is_reported(self):
        self.obj.Name = "Other"
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("object not found: Bamboo", str(ctx.exception))
        self.assertIn("Bamboo_OD", str(ctx.exception))

    def test_wrong_property_reports_expected_and_actual(self):
        stuck = StuckObj("Bamboo", OuterDiameter=2.0)
        self.doc.Objects = [stuck, self.sheet]
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("nothing changed", str(ctx.exception))
        self.assertIn("OuterDiameter", str(ctx.exception))
        self.assertIn("expected", str(ctx.exception))

    def test_recompute_raising_is_reported(self):
        self.doc.raise_recompute = True
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("nothing changed", str(ctx.exception))
        self.assertIn("recompute", str(ctx.exception))

    def test_recompute_invalid_object_is_named(self):
        self.obj.State = "Invalid"
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("nothing changed", str(ctx.exception))
        self.assertIn("Bamboo", str(ctx.exception))

    def test_unknown_binding_kind_is_reported(self):
        self.study["parameters"][0]["binding"] = {"kind": "magic"}
        self.study_path.write_text(json.dumps(self.study, indent=2) + "\n")
        self.optimization["study_sha256"] = apply_optimum.sha256_file(
            self.study_path)
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("unknown binding kind: 'magic'", str(ctx.exception))

    def test_restore_undoes_document_properties(self):
        self.apply()
        self.assertAlmostEqual(self.obj.get("OuterDiameter"), 42.0, places=6)
        restored = apply_optimum.restore(self.study_path,
                                         backup_directory=self.backups,
                                         doc=self.doc)
        self.assertTrue(restored["model"]["ok"], restored["model"])
        self.assertAlmostEqual(self.obj.get("OuterDiameter"), 2.0, places=6)
        self.assertAlmostEqual(self.sheet.get("wall"), 2.0, places=6)

    def test_no_document_keeps_study_write(self):
        result = self.apply(doc=False)
        self.assertIsNone(result["model"]["ok"])
        self.assertIn("no active document", result["model"]["reason"])
        self.assertTrue(Path(result["backup"]).is_file())


class TestTransactional(Base):
    def doc_setup(self, stuck=False, values=None):
        self.study_path.write_text(json.dumps(make_study(), indent=2) + "\n")
        study = json.loads(self.study_path.read_text())
        study["parameters"] = [
            {"id": "Bamboo_OD", "name": "Bamboo_OD", "type": "continuous",
             "min": 2, "max": 20, "unit": "cm",
             "value": (values or {}).get("Bamboo_OD"),
             "binding": {"kind": "property", "object": "Bamboo",
                         "property": "OuterDiameter"}},
            {"id": "Bamboo_wall_thickness", "name": "Bamboo_wall_thickness",
             "type": "continuous", "min": 1, "max": 10, "unit": "mm",
             "value": (values or {}).get("Bamboo_wall_thickness"),
             "binding": {"kind": "spreadsheet", "object": "Params",
                         "alias": "wall"}},
        ]
        self.study_path.write_text(json.dumps(study, indent=2) + "\n")
        self.optimization = make_optimization(
            self.study_path, values={"Bamboo_OD": 4.2,
                                     "Bamboo_wall_thickness": 4.5})
        obj = (StuckObj if stuck else StubObj)("Bamboo", OuterDiameter=2.0)
        sheet = StubSpreadsheet("Params", wall=2.0)
        self.doc = StubDoc([obj, sheet])
        return obj, sheet

    def run_apply(self, **kwargs):
        rows = apply_optimum.preview(json.loads(self.study_path.read_text()),
                                     self.optimization)
        return apply_optimum.apply(
            self.study_path, self.optimization, rows=rows,
            appdata=self.tmp / "appdata", backup_directory=self.backups,
            doc=self.doc, **kwargs)

    def test_study_failure_leaves_model_untouched(self):
        obj, sheet = self.doc_setup()
        original = self.study_path.read_bytes()
        real = apply_optimum._atomic_write

        def failing(path, text):
            if str(path).endswith("study.json"):
                raise OSError("disk full")
            return real(path, text)

        with mock.patch.object(apply_optimum, "_atomic_write",
                               side_effect=failing):
            with self.assertRaises(apply_optimum.ApplyError) as ctx:
                self.run_apply()
        self.assertIn("nothing changed", str(ctx.exception))
        self.assertEqual(obj.get("OuterDiameter"), 2.0)
        self.assertEqual(sheet.get("wall"), 2.0)
        self.assertEqual(self.study_path.read_bytes(), original)
        self.assertFalse(apply_optimum.marker_path(self.study_path).exists())

    def test_model_failure_rolls_back_study(self):
        self.doc_setup(stuck=True)
        original = self.study_path.read_bytes()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.run_apply()
        self.assertIn("nothing changed", str(ctx.exception))
        self.assertIn("OuterDiameter", str(ctx.exception))
        self.assertEqual(self.study_path.read_bytes(), original)
        self.assertFalse(apply_optimum.marker_path(self.study_path).exists())

    def test_already_equal_succeeds_syncs_and_marks(self):
        obj, sheet = self.doc_setup(values={"Bamboo_OD": 4.2,
                                            "Bamboo_wall_thickness": 4.5})
        before = self.study_path.read_bytes()
        result = self.run_apply()
        self.assertFalse(result["study_changed"])
        self.assertTrue(result["already_equal"])
        self.assertIn("already matches", result["message"])
        self.assertEqual(self.study_path.read_bytes(), before)
        self.assertAlmostEqual(obj.get("OuterDiameter"), 42.0, places=6)
        self.assertAlmostEqual(sheet.get("wall"), 4.5, places=6)
        self.assertTrue(apply_optimum.marker_path(self.study_path).is_file())
        self.assertTrue(Path(result["backup"]).is_file())
        marker = json.loads(apply_optimum.marker_path(
            self.study_path).read_text())
        self.assertTrue(marker["already_equal"])

    def test_restore_with_marker_reverts_both(self):
        obj, sheet = self.doc_setup()
        original = self.study_path.read_bytes()
        self.run_apply()
        result = apply_optimum.restore(self.study_path,
                                       backup_directory=self.backups,
                                       doc=self.doc)
        # T-217: the default restore unwinds to the original parameters.
        self.assertTrue(result["message"].startswith(
            "Restored original parameters (undid 1 apply since "))
        self.assertTrue(result["message"].endswith(
            ": study and model restored"))
        self.assertEqual(self.study_path.read_bytes(), original)
        self.assertAlmostEqual(obj.get("OuterDiameter"), 2.0, places=6)
        self.assertAlmostEqual(sheet.get("wall"), 2.0, places=6)
        self.assertFalse(apply_optimum.marker_path(self.study_path).exists())

    def test_restore_without_marker_refuses(self):
        # T-215: without this study's history nothing is chosen from the
        # global backup folder; study and model stay as they are.
        obj, sheet = self.doc_setup()
        self.run_apply()
        applied = self.study_path.read_bytes()
        apply_optimum.marker_path(self.study_path).unlink()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            apply_optimum.restore(self.study_path,
                                  backup_directory=self.backups,
                                  doc=self.doc)
        self.assertIn("nothing to restore", str(ctx.exception))
        self.assertEqual(self.study_path.read_bytes(), applied)
        self.assertAlmostEqual(obj.get("OuterDiameter"), 42.0, places=6)

    def test_noop_apply_still_backs_up(self):
        self.doc_setup(values={"Bamboo_OD": 4.2,
                               "Bamboo_wall_thickness": 4.5})
        result = self.run_apply()
        self.assertTrue(Path(result["backup"]).is_file())
        self.assertEqual(len(list(self.backups.glob("study-*.json"))), 1)


class Constraint:
    def __init__(self, name, value):
        self.Name = name
        self.Value = value


class StubSketch:
    def __init__(self, name, constraints, stuck=False):
        self.Name = name
        self.Constraints = list(constraints)
        self.State = ""
        self.stuck = stuck

    def getDatum(self, index):
        return self.Constraints[index].Value

    def setDatum(self, index, value):
        if self.stuck:
            return None
        self.Constraints[index].Value = getattr(value, "Value", value)


class TestConstraintBindings(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apply-sketch-"))
        self.study_path = self.tmp / "study.json"
        self.study = make_study()
        self.study["parameters"] = [
            {"id": "Bamboo_OD", "name": "Bamboo_OD", "type": "continuous",
             "min": 2, "max": 20, "unit": "cm",
             "binding": {"kind": "constraint", "sketch": "Sketch.1",
                         "constraint": "OD"}},
            {"id": "Bamboo_Wall_Thickness", "name": "Bamboo_Wall_Thickness",
             "type": "continuous", "min": 1, "max": 10, "unit": "mm",
             "binding": {"kind": "constraint", "sketch": "Sketch.3",
                         "constraint": "Wall"}},
        ]
        self.study_path.write_text(json.dumps(self.study, indent=2) + "\n")
        self.optimization = make_optimization(
            self.study_path, values={"Bamboo_OD": 4.2,
                                     "Bamboo_Wall_Thickness": 4.5})
        self.od = StubSketch("Sketch.1", [Constraint("OD", 2.0)])
        self.wall = StubSketch("Sketch.3", [Constraint("Wall", 2.0)])
        self.doc = StubDoc([self.od, self.wall])
        self.backups = self.tmp / "backups"

    def apply(self, **kwargs):
        rows = apply_optimum.preview(json.loads(self.study_path.read_text()),
                                     self.optimization)
        return apply_optimum.apply(
            self.study_path, self.optimization, rows=rows,
            appdata=self.tmp / "appdata", backup_directory=self.backups,
            doc=self.doc, **kwargs)

    def test_by_name_and_unit_conversion(self):
        result = self.apply()
        self.assertTrue(result["model"]["ok"], result["model"])
        self.assertAlmostEqual(self.od.getDatum(0), 42.0, places=6)
        self.assertAlmostEqual(self.wall.getDatum(0), 4.5, places=6)
        records = {item["parameter"]: item
                   for item in result["model"]["parameters"]}
        self.assertEqual(records["Bamboo_OD"]["index"], 0)
        self.assertEqual(records["Bamboo_OD"]["before"], 2.0)
        self.assertEqual(records["Bamboo_OD"]["after"], 42.0)

    def test_by_one_based_index(self):
        self.study["parameters"][0]["binding"] = {
            "kind": "constraint", "sketch": "Sketch.1", "index": 1}
        self.study_path.write_text(json.dumps(self.study, indent=2) + "\n")
        self.optimization["study_sha256"] = apply_optimum.sha256_file(
            self.study_path)
        result = self.apply()
        self.assertTrue(result["model"]["ok"], result["model"])
        self.assertAlmostEqual(self.od.getDatum(0), 42.0, places=6)

    def test_none_read_fails_before_write(self):
        self.od.Constraints[0].Value = None
        self.od.getDatum = lambda index: None
        before = self.study_path.read_bytes()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("cannot read constraint", str(ctx.exception))
        self.assertIn("Sketch.1", str(ctx.exception))
        self.assertEqual(self.study_path.read_bytes(), before)

    def test_unknown_and_ambiguous(self):
        self.od.Constraints[0].Name = "Other"
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("unknown constraint: OD on Sketch.1", str(ctx.exception))
        self.od.Constraints.append(Constraint("Other", 1.0))
        self.study["parameters"][0]["binding"] = {
            "kind": "constraint", "sketch": "Sketch.1", "constraint": "Other"}
        self.study_path.write_text(json.dumps(self.study, indent=2) + "\n")
        self.optimization["study_sha256"] = apply_optimum.sha256_file(
            self.study_path)
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("ambiguous constraint: Other", str(ctx.exception))

    def test_rollback_restores_constraints(self):
        self.doc.raise_recompute = True
        original = self.study_path.read_bytes()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        self.assertIn("nothing changed", str(ctx.exception))
        self.assertEqual(self.study_path.read_bytes(), original)
        self.assertAlmostEqual(self.od.getDatum(0), 2.0, places=6)
        self.assertAlmostEqual(self.wall.getDatum(0), 2.0, places=6)

    def test_rollback_failure_is_reported_not_noop(self):
        self.od._value = 2.0
        self.od.getDatum = lambda index: self.od._value
        self.od.setDatum = lambda index, value: setattr(
            self.od, "_value", 60.729)
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.apply()
        text = str(ctx.exception)
        self.assertNotIn("nothing changed", text)
        self.assertIn("rollback failed", text)
        self.assertIn("Sketch.1", text)


class QuantityStub:
    """Stores millimetres internally, like FreeCAD.Quantity."""

    def __init__(self, millimetres, unit="mm"):
        self.Value = millimetres
        self.Unit = unit

    def getValueAs(self, unit):
        factor = {"mm": 1.0, "cm": 10.0, "m": 1000.0}.get(
            str(unit).lower(), 1.0)
        return self.Value / factor

    def __str__(self):
        return "%s %s" % (self.Value, self.Unit)


class VectorStub:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


class EnumStub:
    pass


class TestJsonable(unittest.TestCase):
    def test_quantity_becomes_float(self):
        self.assertEqual(apply_optimum.jsonable(QuantityStub(4.2)), 4.2)
        self.assertIsInstance(apply_optimum.jsonable(QuantityStub(2.0)), float)

    def test_cm_value_is_stored_in_mm(self):
        value = apply_optimum.jsonable(QuantityStub(42.0), unit="cm")
        self.assertAlmostEqual(value, 42.0, places=9)
        self.assertIsInstance(value, float)

    def test_vector_becomes_list(self):
        self.assertEqual(
            apply_optimum.jsonable(VectorStub(1, 2, 3)), [1.0, 2.0, 3.0])

    def test_nested_structures_recurse(self):
        payload = {"a": [QuantityStub(1.0), {"b": VectorStub(1, 2, 3)}],
                   "c": (2, 3)}
        self.assertEqual(
            apply_optimum.jsonable(payload),
            {"a": [1.0, {"b": [1.0, 2.0, 3.0]}], "c": [2, 3]})

    def test_enum_and_path_become_text(self):
        enum = EnumStub()
        self.assertEqual(apply_optimum.jsonable(enum), str(enum))
        self.assertIsInstance(apply_optimum.jsonable(enum), str)
        self.assertEqual(apply_optimum.jsonable(Path("/tmp/x")), "/tmp/x")

    def test_unknown_object_warns_and_stringifies(self):
        warnings = []
        value = apply_optimum.jsonable(object(), warnings=warnings)
        self.assertIsInstance(value, str)
        self.assertEqual(len(warnings), 1)

    def test_whole_record_is_json_serializable(self):
        payload = {"model": {"parameters": [
            {"before": QuantityStub(2.0), "after": QuantityStub(42.0),
             "vector": VectorStub(0, 0, 1), "enum": EnumStub(),
             "path": Path("/tmp/study.json"), "nested": [1, {"q": QuantityStub(3)}]}]}}
        record = apply_optimum.jsonable(payload)
        text = json.dumps(record)
        self.assertIn('"after": 42.0', text)
        self.assertEqual(json.loads(text), record)


class TestMarkerBookkeeping(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apply-marker-"))
        self.study_path = self.tmp / "study.json"
        self.study = make_study()
        self.study["parameters"] = [
            {"id": "Bamboo_OD", "name": "Bamboo_OD", "type": "continuous",
             "min": 2, "max": 20, "unit": "cm",
             "binding": {"kind": "constraint", "sketch": "Sketch.1",
                         "constraint": "OD"}},
            {"id": "Bamboo_Wall_Thickness", "name": "Bamboo_Wall_Thickness",
             "type": "continuous", "min": 1, "max": 10, "unit": "mm",
             "binding": {"kind": "constraint", "sketch": "Sketch.3",
                         "constraint": "Wall"}},
        ]
        self.study_path.write_text(json.dumps(self.study, indent=2) + "\n")
        self.optimization = make_optimization(
            self.study_path, values={"Bamboo_OD": 4.2,
                                     "Bamboo_Wall_Thickness": 4.5})
        self.od = StubSketch("Sketch.1", [Constraint("OD", 2.0)])
        self.wall = StubSketch("Sketch.3", [Constraint("Wall", 2.0)])
        self.doc = StubDoc([self.od, self.wall])
        self.backups = self.tmp / "backups"

    def apply(self):
        rows = apply_optimum.preview(self.study, self.optimization)
        return apply_optimum.apply(
            self.study_path, self.optimization, rows=rows,
            appdata=self.tmp / "appdata", backup_directory=self.backups,
            doc=self.doc)

    def test_marker_is_valid_json_with_plain_numbers(self):
        result = self.apply()
        marker = Path(result["marker"])
        data = json.loads(marker.read_text(encoding="utf-8"))
        self.assertTrue(result["marker_ok"])
        self.assertNotIn("Quantity", marker.read_text(encoding="utf-8"))
        for record in data["model"]["parameters"]:
            for key in ("before", "after"):
                self.assertIsInstance(record[key], float)
        self.assertAlmostEqual(
            data["model"]["parameters"][0]["after"], 42.0, places=6)

    def test_marker_failure_keeps_verified_changes(self):
        real_write = apply_optimum._atomic_write

        def flaky(path, text):
            if Path(path).name == apply_optimum.MARKER:
                raise ValueError("Object of type Quantity is not JSON serializable")
            return real_write(path, text)

        apply_optimum._atomic_write = flaky
        try:
            result = self.apply()
        finally:
            apply_optimum._atomic_write = real_write
        self.assertFalse(result["marker_ok"])
        self.assertIn("applied, but restore record incomplete", result["message"])
        self.assertIn("Quantity is not JSON serializable", result["message"])
        self.assertIn("applied, but restore record incomplete",
                      result["warnings"][-1])
        self.assertAlmostEqual(self.od.getDatum(0), 42.0, places=6)
        self.assertAlmostEqual(self.wall.getDatum(0), 4.5, places=6)
        self.assertTrue(self.doc.Modified)

    def test_study_failure_still_rolls_back(self):
        real_write = apply_optimum._atomic_write

        def flaky(path, text):
            if Path(path).name == "study.json":
                raise OSError("disk full")
            return real_write(path, text)

        before = self.study_path.read_bytes()
        apply_optimum._atomic_write = flaky
        try:
            with self.assertRaises(apply_optimum.ApplyError) as ctx:
                self.apply()
        finally:
            apply_optimum._atomic_write = real_write
        self.assertIn("nothing changed", str(ctx.exception))
        self.assertEqual(self.study_path.read_bytes(), before)
        self.assertAlmostEqual(self.od.getDatum(0), 2.0, places=6)
        self.assertAlmostEqual(self.wall.getDatum(0), 2.0, places=6)

    def test_restore_consumes_stored_float(self):
        result = self.apply()
        marker = json.loads(Path(result["marker"]).read_text(encoding="utf-8"))
        self.assertAlmostEqual(
            marker["model"]["parameters"][0]["before"], 2.0, places=6)
        restored = apply_optimum.restore(
            self.study_path, backup_directory=self.backups, doc=self.doc)
        self.assertTrue(restored["model"]["ok"], restored["model"])
        self.assertAlmostEqual(self.od.getDatum(0), 2.0, places=6)
        self.assertAlmostEqual(self.wall.getDatum(0), 2.0, places=6)


if __name__ == "__main__":
    unittest.main()
