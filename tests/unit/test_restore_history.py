"""T-215 (G-069): Restore is a per-study, transactional undo of Apply optimum.

Covers per-study backups, the apply history stack, drift refusal and force,
rollback on a failed document revert, per-key pruning, legacy markers,
document resolution, and the Run tab button/refresh wiring.
"""

import json
import os
import shutil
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
from OptiFEM.ui import restore_dialog


def make_study(name="joint", od=None, wall=None, part="Tube"):
    return {
        "schema": "optifem/study/v1", "name": name,
        "base_document": "model.FCStd",
        "units": {"length": "mm", "force": "N", "stress": "MPa", "mass": "kg"},
        "parameters": [
            {"id": "Bamboo_OD", "type": "continuous", "min": 20, "max": 90,
             "unit": "mm", "value": od,
             "binding": {"kind": "constraint", "sketch": "Sketch",
                         "constraint_index": 1}},
            {"id": "Bamboo_Wall_Thickness", "type": "continuous",
             "min": 1, "max": 15, "unit": "mm", "value": wall,
             "binding": {"kind": "constraint", "sketch": "Sketch",
                         "constraint_index": 3}},
        ],
        "parts": [{"name": part, "material": "Bamboo"}],
        "materials_file": "materials.csv", "loads": [], "bolts": [],
        "contacts": {"pairs": [], "overrides": []}, "optimization": {},
        "constraints": [], "objective": {}, "solver": {}, "output": {},
    }


class Constraint:
    def __init__(self, name, value):
        self.Name = name
        self.Value = value


class StubSketch:
    """getDatum/setDatum double matching the T-192 test sketches."""

    def __init__(self, name, values, stuck=False):
        self.Name = name
        self.Constraints = [Constraint("c%d" % i, v) for i, v in enumerate(values)]
        self.State = ""
        self.stuck = stuck

    def getDatum(self, index):
        return self.Constraints[index].Value

    def setDatum(self, index, value):
        if self.stuck:
            return None
        self.Constraints[index].Value = float(getattr(value, "Value", value))


class FlakySketch(StubSketch):
    """Refuses writes to one constraint index (injected revert failure)."""

    def __init__(self, name, values):
        super().__init__(name, values)
        self.fail_on = None

    def setDatum(self, index, value):
        if index == self.fail_on:
            raise RuntimeError("injected setDatum failure")
        super().setDatum(index, value)


class StubDoc:
    def __init__(self, objects, name="test_1", filename=None):
        self.Name = name
        self.FileName = filename or ""
        self.Objects = list(objects)
        self.Modified = False
        self.recomputes = 0

    def getObject(self, name):
        for obj in self.Objects:
            if getattr(obj, "Name", None) == name:
                return obj
        return None

    def recompute(self):
        self.recomputes += 1
        self.Modified = True


def optimization(study_path, od, wall, ident="opt-1"):
    return {"schema": "optifem/optimization/v1", "status": "passed",
            "study": str(study_path),
            "chosen": {"id": ident, "values": {"Bamboo_OD": od,
                                               "Bamboo_Wall_Thickness": wall}},
            "study_sha256": apply_optimum.sha256_file(study_path)}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t215-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.backups = self.tmp / "appdata" / "OptiFEM" / "backups"
        self.appdata = self.tmp / "appdata"

    def make(self, name, **kwargs):
        folder = self.tmp / name
        folder.mkdir()
        path = folder / "study.json"
        path.write_text(json.dumps(make_study(name=name, **kwargs), indent=2)
                        + "\n")
        sketch = StubSketch("Sketch", [0.0, 60.0, 0.0, 10.0])
        doc = StubDoc([sketch], name="doc_" + name,
                      filename=str(folder / "model.FCStd"))
        return path, sketch, doc

    def apply(self, path, doc, od, wall, ident="opt-1"):
        return apply_optimum.apply(path, optimization(path, od, wall, ident),
                                   appdata=self.appdata,
                                   backup_directory=self.backups, doc=doc)

    def restore(self, path, doc, **kwargs):
        options = dict(appdata=self.appdata, backup_directory=self.backups,
                       doc=doc, documents=[])
        options.update(kwargs)
        return apply_optimum.restore(path, **options)

    def history(self, path):
        return apply_optimum.load_history(path)[0]


class TestPerStudyBackups(Base):
    def test_two_studies_restore_uses_only_own_backup(self):
        a, sketch_a, doc_a = self.make("A")
        b, sketch_b, doc_b = self.make("B")
        original_a = a.read_bytes()
        original_b = b.read_bytes()
        self.apply(a, doc_a, 50.0, 6.0)
        self.apply(b, doc_b, 70.0, 8.0)  # newest backup overall is B's
        key_a = apply_optimum.study_key(a)
        key_b = apply_optimum.study_key(b)
        self.assertNotEqual(key_a, key_b)
        self.assertEqual(len(apply_optimum.list_backups(self.backups, key_a)), 1)
        result = self.restore(a, doc_a)
        self.assertIn(key_a, Path(result["restored"]).name)
        self.assertEqual(a.read_bytes(), original_a)
        self.assertNotEqual(b.read_bytes(), original_b)  # B untouched
        self.assertAlmostEqual(sketch_a.getDatum(1), 60.0)
        self.assertAlmostEqual(sketch_b.getDatum(1), 70.0)
        self.assertTrue(apply_optimum.marker_path(b).is_file())

    def test_backup_sidecar_records_study_and_sha(self):
        a, _sketch, doc = self.make("A")
        result = self.apply(a, doc, 50.0, 6.0)
        meta = apply_optimum.backup_meta(result["backup"])
        self.assertEqual(meta["key"], apply_optimum.study_key(a))
        self.assertEqual(meta["study"], os.path.realpath(str(a)))
        self.assertEqual(meta["sha256"],
                         apply_optimum.sha256_file(result["backup"]))
        self.assertEqual(meta["kind"], "apply")

    def test_untagged_backups_are_never_chosen(self):
        a, _sketch, doc = self.make("A")
        self.backups.mkdir(parents=True)
        (self.backups / "study-20991231T235959Z.json").write_text(
            json.dumps(make_study(name="A", od=99.0)))
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.restore(a, doc)
        self.assertIn("nothing to restore", str(ctx.exception))
        self.assertIsNone(apply_optimum.restorable(a))

    def test_copied_marker_of_another_study_is_refused(self):
        a, _sketch, doc_a = self.make("A")
        b, _sketch_b, doc_b = self.make("B")
        self.apply(a, doc_a, 50.0, 6.0)
        shutil.copy(str(apply_optimum.marker_path(a)),
                    str(apply_optimum.marker_path(b)))
        before = b.read_bytes()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.restore(b, doc_b)
        self.assertIn("recorded for", str(ctx.exception))
        self.assertEqual(b.read_bytes(), before)
        # A new apply on B starts a fresh history (A's is not inherited).
        self.apply(b, doc_b, 70.0, 8.0)
        self.assertEqual(len(self.history(b)), 1)


class TestHistoryStack(Base):
    def test_apply_twice_restore_twice(self):
        # T-217: one step per call is now the API-only steps=1 mode; the
        # default (GUI) restore unwinds everything (test_restore_original).
        a, sketch, doc = self.make("A")
        original = a.read_bytes()
        self.apply(a, doc, 50.0, 6.0, ident="first")
        first = a.read_bytes()
        self.apply(a, doc, 55.0, 7.0, ident="second")
        history = self.history(a)
        self.assertEqual([item["optimum_id"] for item in history],
                         ["first", "second"])
        for item in history:
            for key in ("backup", "backup_sha256", "hash_before", "hash_after",
                        "model", "document", "document_file", "applied_at"):
                self.assertIn(key, item)
        self.assertEqual(apply_optimum.restorable(a)["optimum_id"], "second")

        result = self.restore(a, doc, steps=1)
        self.assertEqual(a.read_bytes(), first)
        self.assertTrue(result["model"]["ok"], result["model"])
        self.assertAlmostEqual(sketch.getDatum(1), 50.0)
        self.assertAlmostEqual(sketch.getDatum(3), 6.0)
        self.assertEqual(result["remaining"], 1)
        marker = json.loads(apply_optimum.marker_path(a).read_text())
        self.assertEqual(marker["optimum_id"], "first")
        self.assertEqual(len(marker["history"]), 1)
        self.assertFalse(apply_optimum.is_stale(a) is None)

        result = self.restore(a, doc, steps=1)
        self.assertEqual(a.read_bytes(), original)
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)
        self.assertAlmostEqual(sketch.getDatum(3), 10.0)
        self.assertFalse(apply_optimum.marker_path(a).exists())
        self.assertIsNone(apply_optimum.restorable(a))
        self.assertTrue(result["message"].startswith("Reverted apply of "))
        self.assertTrue(result["message"].endswith("study and model restored"))
        with self.assertRaises(apply_optimum.ApplyError):
            self.restore(a, doc)

    def test_restore_is_logged(self):
        a, _sketch, doc = self.make("A")
        self.apply(a, doc, 50.0, 6.0)
        result = self.restore(a, doc)
        log = apply_optimum.log_path(self.appdata).read_text()
        line = [item for item in log.splitlines() if " restore key=" in item][-1]
        self.assertIn(apply_optimum.study_key(a), line)
        self.assertIn(result["restored"], line)
        self.assertIn(result["pre_restore"], line)
        self.assertIn("model=True", line)
        self.assertIn("forced=False", line)


class TestDrift(Base):
    def test_drift_refuses_and_force_keeps_a_copy(self):
        a, sketch, doc = self.make("A")
        original = a.read_bytes()
        self.apply(a, doc, 50.0, 6.0)
        data = json.loads(a.read_text())
        data["name"] = "edited after apply"
        a.write_text(json.dumps(data, indent=2) + "\n")
        edited = a.read_bytes()
        with self.assertRaises(apply_optimum.RestoreDrift) as ctx:
            self.restore(a, doc)
        self.assertIn("changed since the apply", str(ctx.exception))
        self.assertEqual(a.read_bytes(), edited)
        self.assertEqual(len(self.history(a)), 1)
        self.assertAlmostEqual(sketch.getDatum(1), 50.0)

        result = self.restore(a, doc, force=True)
        self.assertTrue(result["forced"])
        self.assertTrue(result["study_drift"])
        self.assertEqual(a.read_bytes(), original)
        pre = Path(result["pre_restore"])
        self.assertTrue(pre.name.endswith("-prerestore.json"))
        self.assertEqual(pre.read_bytes(), edited)
        self.assertEqual(apply_optimum.backup_meta(pre)["kind"], "pre-restore")
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)

    def test_model_drift_is_reported(self):
        a, sketch, doc = self.make("A")
        self.apply(a, doc, 50.0, 6.0)
        sketch.setDatum(1, 52.0)  # edited in FreeCAD after the apply
        plan = apply_optimum.restore_plan(a, self.appdata, self.backups,
                                          doc=doc, documents=[])
        self.assertEqual(len(plan["model_drift"]), 1)
        self.assertIn("Bamboo_OD", plan["model_drift"][0])
        text = restore_dialog.describe(plan)
        self.assertIn("WARNING", text)
        result = self.restore(a, doc)
        self.assertEqual(len(result["model_drift"]), 1)
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)


class TestTransactionalRestore(Base):
    def test_failed_document_revert_rolls_back_everything(self):
        folder = self.tmp / "A"
        folder.mkdir()
        a = folder / "study.json"
        a.write_text(json.dumps(make_study(name="A"), indent=2) + "\n")
        # The restore reverts index 1, then index 3 fails: index 1 must be
        # put back to the applied value and the study bytes rolled back.
        sketch = FlakySketch("Sketch", [0.0, 60.0, 0.0, 10.0])
        doc = StubDoc([sketch], name="doc_A")
        self.apply(a, doc, 50.0, 6.0)
        applied = a.read_bytes()
        marker = apply_optimum.marker_path(a).read_bytes()
        sketch.fail_on = 3
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.restore(a, doc)
        self.assertIn("restore failed; nothing changed", str(ctx.exception))
        self.assertIn("model revert failed", str(ctx.exception))
        self.assertEqual(a.read_bytes(), applied)
        self.assertEqual(apply_optimum.marker_path(a).read_bytes(), marker)
        self.assertEqual(len(self.history(a)), 1)
        sketch.fail_on = None
        self.assertAlmostEqual(sketch.getDatum(1), 50.0)
        self.assertAlmostEqual(sketch.getDatum(3), 6.0)
        # The history still restores once the document behaves.
        self.restore(a, doc)
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)

    def test_failed_study_write_changes_nothing(self):
        a, sketch, doc = self.make("A")
        self.apply(a, doc, 50.0, 6.0)
        applied = a.read_bytes()
        real = apply_optimum._atomic_write

        def failing(path, text):
            if Path(path).name == "study.json":
                raise OSError("disk full")
            return real(path, text)

        with mock.patch.object(apply_optimum, "_atomic_write",
                               side_effect=failing):
            with self.assertRaises(apply_optimum.ApplyError) as ctx:
                self.restore(a, doc)
        self.assertIn("nothing changed", str(ctx.exception))
        self.assertEqual(a.read_bytes(), applied)
        self.assertAlmostEqual(sketch.getDatum(1), 50.0)
        self.assertEqual(len(self.history(a)), 1)

    def test_tampered_backup_is_refused(self):
        a, sketch, doc = self.make("A")
        result = self.apply(a, doc, 50.0, 6.0)
        Path(result["backup"]).write_text("{}")
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.restore(a, doc)
        self.assertIn("changed: sha256", str(ctx.exception))
        self.assertAlmostEqual(sketch.getDatum(1), 50.0)

    def test_missing_backup_is_refused(self):
        a, _sketch, doc = self.make("A")
        result = self.apply(a, doc, 50.0, 6.0)
        Path(result["backup"]).unlink()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.restore(a, doc)
        self.assertIn("backup missing", str(ctx.exception))

    def test_failed_apply_keeps_previous_history(self):
        a, sketch, doc = self.make("A")
        self.apply(a, doc, 50.0, 6.0)
        sketch.stuck = True
        with self.assertRaises(apply_optimum.ApplyError):
            self.apply(a, doc, 55.0, 7.0)
        sketch.stuck = False
        self.assertEqual(len(self.history(a)), 1)
        self.restore(a, doc)
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)


class TestPruning(Base):
    def test_keeps_ten_per_key_and_referenced_backups(self):
        a, _sketch, doc = self.make("A")
        self.apply(a, doc, 50.0, 6.0)
        referenced = self.history(a)[0]["backup"]
        key = apply_optimum.study_key(a)
        other = "f" * apply_optimum.KEY_LENGTH
        for index in range(15):
            for owner in (key, other):
                name = "study-%s-2099010%dT0000%02dZ.json" % (
                    owner, 1 + index // 10, index)
                (self.backups / name).write_text("{}")
        self.apply(a, doc, 55.0, 7.0)
        mine = apply_optimum.list_backups(self.backups, key)
        names = [p.name for p in mine]
        # The 15 fakes are newer: newest 10 kept, plus both referenced ones.
        self.assertEqual(len(mine), 12)
        self.assertIn(Path(referenced).name, names)
        for item in self.history(a):
            self.assertTrue(Path(item["backup"]).is_file())
        self.assertEqual(len(apply_optimum.list_backups(self.backups, other)),
                         15)

    def test_prune_helper_never_deletes_protected(self):
        self.backups.mkdir(parents=True)
        key = "a" * apply_optimum.KEY_LENGTH
        paths = []
        for index in range(14):
            path = self.backups / ("study-%s-20990101T0000%02dZ.json"
                                   % (key, index))
            path.write_text("{}")
            paths.append(path)
        removed = apply_optimum._prune_backups(self.backups, key,
                                               protected=[paths[0]])
        self.assertEqual(len(removed), 3)
        self.assertTrue(paths[0].is_file())
        self.assertEqual(len(apply_optimum.list_backups(self.backups, key)), 11)


class TestLegacyMarker(Base):
    def legacy(self, path, backup, hash_before, sketch_values=None):
        marker = {"schema": "optifem/apply/v1", "optimum_id": "old",
                  "study": str(path), "hash_before": hash_before,
                  "hash_after": apply_optimum.sha256_file(path),
                  "parameters": [], "backup": str(backup),
                  "model": {"ok": True, "document": "doc_A",
                            "parameters": sketch_values or []},
                  "applied_at": "2026-11-01T10:00:00Z"}
        apply_optimum.marker_path(path).write_text(json.dumps(marker))

    def test_legacy_marker_with_matching_hash_is_accepted(self):
        a, sketch, doc = self.make("A")
        self.backups.mkdir(parents=True)
        original = a.read_bytes()
        backup = self.backups / "study-20261101T100000Z.json"
        backup.write_bytes(original)
        data = json.loads(a.read_text())
        data["parameters"][0]["value"] = 50.0
        a.write_text(json.dumps(data, indent=2) + "\n")
        sketch.setDatum(1, 50.0)
        self.legacy(a, backup, apply_optimum.sha256_file(backup),
                    [{"parameter": "Bamboo_OD", "kind": "constraint",
                      "object": "Sketch", "property": "c1", "index": 1,
                      "before": 60.0, "after": 50.0}])
        self.assertIsNotNone(apply_optimum.restorable(a))
        result = self.restore(a, doc)
        self.assertEqual(a.read_bytes(), original)
        self.assertTrue(result["model"]["ok"], result["model"])
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)
        self.assertFalse(apply_optimum.marker_path(a).exists())

    def test_legacy_marker_with_same_study_content_is_accepted(self):
        a, _sketch, doc = self.make("A")
        self.backups.mkdir(parents=True)
        backup = self.backups / "study-20261101T100000Z.json"
        backup.write_text(json.dumps(make_study(name="A", od=40.0)))
        self.legacy(a, backup, "0" * 64)
        result = self.restore(a, doc)
        self.assertEqual(json.loads(a.read_text())["parameters"][0]["value"],
                         40.0)
        self.assertIsNone(result["model"]["ok"])

    def test_legacy_marker_of_another_study_is_refused(self):
        a, _sketch, doc = self.make("A")
        self.backups.mkdir(parents=True)
        backup = self.backups / "study-20261101T100000Z.json"
        backup.write_text(json.dumps(make_study(name="X", part="Other")))
        self.legacy(a, backup, "0" * 64)
        before = a.read_bytes()
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.restore(a, doc)
        self.assertIn("does not match this study", str(ctx.exception))
        self.assertEqual(a.read_bytes(), before)
        self.assertIsNone(apply_optimum.restorable(a))

    def test_legacy_marker_with_missing_backup_is_refused(self):
        a, _sketch, doc = self.make("A")
        self.legacy(a, self.backups / "study-20261101T100000Z.json", "0" * 64)
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.restore(a, doc)
        self.assertIn("backup missing", str(ctx.exception))

    def test_apply_on_top_of_legacy_marker_keeps_it_in_history(self):
        a, sketch, doc = self.make("A")
        self.backups.mkdir(parents=True)
        original = a.read_bytes()
        backup = self.backups / "study-20261101T100000Z.json"
        backup.write_bytes(original)
        self.legacy(a, backup, apply_optimum.sha256_file(backup))
        self.apply(a, doc, 50.0, 6.0)
        history = self.history(a)
        self.assertEqual(len(history), 2)
        self.assertTrue(history[0]["legacy"])


class TestDocumentResolution(Base):
    def test_matches_by_filename_and_never_touches_another_document(self):
        a, sketch, doc = self.make("A")
        self.apply(a, doc, 50.0, 6.0)
        # Same Name, different file, open and active: must not be touched.
        decoy_sketch = StubSketch("Sketch", [0.0, 50.0, 0.0, 6.0])
        decoy = StubDoc([decoy_sketch], name=doc.Name,
                        filename=str(self.tmp / "other.FCStd"))
        result = self.restore(a, decoy, documents=[decoy, doc])
        self.assertTrue(result["model"]["ok"], result["model"])
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)
        self.assertAlmostEqual(decoy_sketch.getDatum(1), 50.0)

    def test_closed_document_is_opened_from_recorded_file(self):
        a, sketch, doc = self.make("A")
        Path(doc.FileName).write_text("fcstd")
        self.apply(a, doc, 50.0, 6.0)
        opened = []

        def opener(path):
            opened.append(path)
            return doc

        plan = apply_optimum.restore_plan(a, self.appdata, self.backups,
                                          documents=[])
        self.assertEqual(plan["document"]["status"], "closed")
        self.assertIn("will be opened", restore_dialog.describe(plan))
        result = apply_optimum.restore(a, appdata=self.appdata,
                                       backup_directory=self.backups,
                                       documents=[], opener=opener)
        self.assertEqual(opened, [doc.FileName])
        self.assertTrue(result["opened"])
        self.assertTrue(result["model"]["ok"], result["model"])
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)

    def test_missing_document_restores_study_only_and_says_so(self):
        a, sketch, doc = self.make("A")
        original = a.read_bytes()
        self.apply(a, doc, 50.0, 6.0)
        result = apply_optimum.restore(a, appdata=self.appdata,
                                       backup_directory=self.backups,
                                       documents=[])
        self.assertEqual(a.read_bytes(), original)
        self.assertIsNone(result["model"]["ok"])
        self.assertIn("model not restored:", result["message"])
        self.assertIn("not open", result["message"])
        self.assertAlmostEqual(sketch.getDatum(1), 50.0)

    def test_fake_document_values_reverted_and_verified(self):
        a, sketch, doc = self.make("A")
        self.apply(a, doc, 50.0, 6.0)
        recomputes = doc.recomputes
        result = self.restore(a, doc)
        records = result["model"]["parameters"]
        self.assertEqual(len(records), 2)
        self.assertTrue(all(item["ok"] for item in records))
        self.assertEqual(doc.recomputes, recomputes + 1)
        self.assertTrue(doc.Modified)
        self.assertEqual([round(sketch.getDatum(i), 6) for i in (1, 3)],
                         [60.0, 10.0])


class TestDescribe(Base):
    def test_confirmation_lists_values_document_and_time(self):
        a, _sketch, doc = self.make("A")
        self.apply(a, doc, 50.0, 6.0, ident="opt-7")
        plan = apply_optimum.restore_plan(a, self.appdata, self.backups,
                                          doc=doc, documents=[])
        text = restore_dialog.describe(plan)
        self.assertIn(plan["applied_at"], text)
        self.assertIn("opt-7", text)
        self.assertIn("undo 1 apply since", text)
        self.assertIn("(current -> original)", text)
        self.assertIn("Bamboo_OD: 50 -> unset", text)
        self.assertIn("Sketch.c1: 50 -> 60", text)
        self.assertIn("Document doc_A", text)


def _qt_available():
    try:
        from PySide6 import QtWidgets  # noqa: F401
        return True
    except Exception:
        try:
            from PySide2 import QtWidgets  # noqa: F401
            return True
        except Exception:
            return False


class FakePanel:
    def __init__(self, study_path):
        self.study_path = study_path
        self.loads = 0

    def load(self):
        self.loads += 1


class FakeScroll:
    def __init__(self, widget):
        self._widget = widget

    def widget(self):
        return self._widget


class TestPanelRefreshHook(Base):
    def test_constraints_panel_of_this_study_reloads(self):
        from OptiFEM.gui import panel_refresh
        a, _sketch, _doc = self.make("A")
        b, _sketch_b, _doc_b = self.make("B")
        mine, other = FakePanel(a), FakePanel(b)

        class Widget:
            pass

        first, second = Widget(), Widget()
        first.constraints_panel = mine
        second.constraints_panel = other
        docks = type("Docks", (), {"_TABS": {"constraints": FakeScroll(first),
                                             "other": FakeScroll(second)}})
        refreshed = panel_refresh.refresh_open_panels(a, docks_module=docks)
        self.assertEqual(refreshed, ["constraints"])
        self.assertEqual((mine.loads, other.loads), (1, 0))


@unittest.skipUnless(_qt_available(), "Qt bindings not available (host); "
                     "runs in the snap --unit/--all")
class TestRunWidgetRestore(Base):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        # Other suites may re-import OptiFEM, so patch the module object the
        # Run widget actually uses as well as this module's reference.
        from OptiFEM.gui import run_widget
        modules = {id(apply_optimum): apply_optimum,
                   id(run_widget.apply_optimum): run_widget.apply_optimum}
        patches = []
        for module in modules.values():
            patches.append(mock.patch.object(module, "backup_dir",
                                             return_value=self.backups))
            patches.append(mock.patch.object(module, "log_path",
                                             return_value=self.tmp / "apply.log"))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.widgets = []

    def tearDown(self):
        for widget in self.widgets:
            widget.timer.stop()
            widget.watch_timer.stop()
            widget.widget.deleteLater()

    def build(self, path, confirm=None, hook=None):
        from OptiFEM.gui import run_widget
        widget = run_widget.Run.create(
            None, path, path.parent / "run",
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kwargs: (4242, ["stub"]),
            restore_confirm=confirm or (lambda plan: True),
            panel_refresh=hook)
        self.widgets.append(widget)
        return widget

    def test_button_per_study_and_refresh_hook(self):
        a, _sketch, _doc = self.make("A")
        b, _sketch_b, _doc_b = self.make("B")
        original = a.read_bytes()
        apply_optimum.apply(a, optimization(a, 50.0, 6.0), doc=None)
        calls = []
        widget_a = self.build(a, hook=lambda path, skip=None:
                              calls.append(Path(path)) or ["study"])
        widget_b = self.build(b)
        self.assertTrue(widget_a.restore_button.isEnabled())
        entry = apply_optimum.restorable(a)
        self.assertIn(entry["applied_at"], widget_a.restore_button.toolTip())
        self.assertFalse(widget_b.restore_button.isEnabled())
        self.assertFalse(widget_b.restore_study())

        self.assertTrue(widget_a.restore_study())
        self.assertEqual(a.read_bytes(), original)
        self.assertEqual(calls, [a])
        self.assertEqual(widget_a.restore_button.text(),
                         "Restore original parameters")
        self.assertTrue(widget_a.status_label.text().startswith(
            "Restored original parameters (undid 1 apply since %s)"
            % entry["applied_at"]))
        self.assertIn("model not restored", widget_a.failure_label.text())
        self.assertFalse(widget_a.restore_button.isEnabled())

    def test_cancel_and_drift_force(self):
        a, _sketch, _doc = self.make("A")
        original = a.read_bytes()
        apply_optimum.apply(a, optimization(a, 50.0, 6.0), doc=None)
        data = json.loads(a.read_text())
        data["name"] = "edited"
        a.write_text(json.dumps(data, indent=2) + "\n")
        edited = a.read_bytes()
        seen = []
        widget = self.build(a, confirm=lambda plan: seen.append(plan) and False,
                            hook=lambda path, skip=None: [])
        self.assertFalse(widget.restore_study())
        self.assertEqual(a.read_bytes(), edited)
        self.assertTrue(seen[0]["study_drift"])
        widget.restore_confirm = lambda plan: True
        self.assertTrue(widget.restore_study())
        self.assertEqual(a.read_bytes(), original)
        pres = [item for item in apply_optimum.list_backups(
                    self.backups, apply_optimum.study_key(a))
                if apply_optimum.parse_backup_name(item)["prerestore"]]
        self.assertEqual(len(pres), 1, [p.name for p in pres])
        self.assertEqual(pres[0].read_bytes(), edited)

    def test_failure_is_shown_and_nothing_changes(self):
        a, _sketch, _doc = self.make("A")
        result = apply_optimum.apply(a, optimization(a, 50.0, 6.0), doc=None)
        Path(result["backup"]).write_text("{}")
        applied = a.read_bytes()
        widget = self.build(a, hook=lambda path, skip=None: [])
        self.assertFalse(widget.restore_study())
        self.assertIn("Restore original parameters:",
                      widget.failure_label.text())
        self.assertIn("sha256", widget.failure_label.text())
        self.assertEqual(a.read_bytes(), applied)


if __name__ == "__main__":
    unittest.main()
