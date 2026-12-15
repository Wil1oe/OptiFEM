"""T-217: Restore original parameters unwinds every Apply optimum at once,
and pre-existing CAD problems are surfaced as a non-blocking model note.
"""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import apply_optimum, geometry_check
from OptiFEM.ui import restore_dialog
from tests.envguard import FakeMeminfoMixin  # noqa: E402  (T-224)

from tests.unit.test_restore_history import (  # noqa: E402
    Base, FlakySketch, StubDoc, make_study, _qt_available)


def partial_optimization(study_path, values, ident):
    return {"schema": "optifem/optimization/v1", "status": "passed",
            "study": str(study_path),
            "chosen": {"id": ident, "values": dict(values)},
            "study_sha256": apply_optimum.sha256_file(study_path)}


class Shape:
    def __init__(self, valid):
        self._valid = valid
        self.Solids = [object()]
        self.Volume = 1000.0

    def isValid(self):
        return self._valid() if callable(self._valid) else self._valid


class Feature:
    """PartDesign-like object with a Label and an owning Body."""

    def __init__(self, name, label, type_id, valid, body=None):
        self.Name = name
        self.Label = label
        self.TypeId = type_id
        self.State = []
        self._valid = valid
        self._body = body
        self.InList = [body] if body is not None else []

    @property
    def Shape(self):
        return Shape(self._valid)

    def isValid(self):  # DocumentObject.isValid: no recompute error
        return True

    def getParentGeoFeatureGroup(self):
        return self._body


class CadSketch(FlakySketch):
    """Sketch with dependents, like Sketch -> Pad001/Body001 in test-1."""

    InListRecursive = []


def cad_model(pad_valid):
    sketch = CadSketch("Sketch", [0.0, 60.0, 0.0, 10.0])
    body = Feature("Body001", "Hardwood_Connector", "PartDesign::Body",
                   lambda: pad_valid(sketch))
    pad = Feature("Pad001", "Internal", "PartDesign::Pad",
                  lambda: pad_valid(sketch), body=body)
    sketch.InListRecursive = [pad, body]
    return sketch, pad, body


def coincident(sketch):
    """Pad001 is invalid exactly at the original OD (bore = Ø30 circle)."""
    return abs(sketch.getDatum(1) - 60.0) > 1e-9


class RestoreOriginalBase(Base):
    def make_original(self, name, pad_valid=coincident):
        folder = self.tmp / name
        folder.mkdir()
        path = folder / "study.json"
        path.write_text(json.dumps(make_study(name=name, od=60.0, wall=10.0),
                                   indent=2) + "\n")
        sketch, pad, body = cad_model(pad_valid)
        doc = StubDoc([sketch, pad, body], name="doc_" + name,
                      filename=str(folder / "model.FCStd"))
        return path, sketch, doc

    def apply_values(self, path, doc, values, ident):
        return apply_optimum.apply(
            path, partial_optimization(path, values, ident),
            appdata=self.appdata, backup_directory=self.backups, doc=doc)

    def two_applies(self, path, doc):
        # First apply touches only the OD; the second also the wall.
        self.apply_values(path, doc, {"Bamboo_OD": 50.0}, "first")
        self.apply_values(path, doc, {"Bamboo_OD": 55.0,
                                      "Bamboo_Wall_Thickness": 7.0}, "second")


class TestRestoreOriginal(RestoreOriginalBase):
    def test_two_applies_one_restore_returns_original(self):
        a, sketch, doc = self.make_original("A")
        original = a.read_bytes()
        self.two_applies(a, doc)
        self.assertEqual(len(self.history(a)), 2)
        self.assertAlmostEqual(sketch.getDatum(3), 7.0)
        result = self.restore(a, doc)
        self.assertEqual(a.read_bytes(), original)
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)
        # Touched only by the second apply: back to its pre-second value.
        self.assertAlmostEqual(sketch.getDatum(3), 10.0)
        self.assertFalse(apply_optimum.marker_path(a).exists())
        self.assertEqual(self.history(a), [])
        self.assertIsNone(apply_optimum.restorable(a))
        self.assertEqual(result["undone"], 2)
        self.assertEqual(result["remaining"], 0)
        self.assertTrue(result["model"]["ok"], result["model"])
        self.assertTrue(result["message"].startswith(
            "Restored original parameters (undid 2 applies since "))
        self.assertIn(result["first_applied_at"], result["message"])
        self.assertTrue(result["message"].endswith(
            ": study and model restored"))
        log = apply_optimum.log_path(self.appdata).read_text()
        line = [item for item in log.splitlines() if " restore key=" in item][-1]
        self.assertIn("mode=original", line)
        self.assertIn("undone=2", line)
        self.assertIn("remaining=0", line)
        with self.assertRaises(apply_optimum.ApplyError):
            self.restore(a, doc)

    def test_one_pre_restore_copy(self):
        a, _sketch, doc = self.make_original("A")
        self.two_applies(a, doc)
        applied = a.read_bytes()
        result = self.restore(a, doc)
        key = apply_optimum.study_key(a)
        pres = [item for item in apply_optimum.list_backups(self.backups, key)
                if apply_optimum.parse_backup_name(item)["prerestore"]]
        self.assertEqual(len(pres), 1)
        self.assertEqual(Path(result["pre_restore"]).read_bytes(), applied)

    def test_drift_refused_and_force_works(self):
        a, sketch, doc = self.make_original("A")
        original = a.read_bytes()
        self.two_applies(a, doc)
        data = json.loads(a.read_text())
        data["name"] = "edited after the second apply"
        a.write_text(json.dumps(data, indent=2) + "\n")
        edited = a.read_bytes()
        marker = apply_optimum.marker_path(a).read_bytes()
        with self.assertRaises(apply_optimum.RestoreDrift) as ctx:
            self.restore(a, doc)
        self.assertIn("changed since the apply", str(ctx.exception))
        self.assertEqual(a.read_bytes(), edited)
        self.assertEqual(apply_optimum.marker_path(a).read_bytes(), marker)
        self.assertAlmostEqual(sketch.getDatum(1), 55.0)
        result = self.restore(a, doc, force=True)
        self.assertTrue(result["forced"])
        self.assertEqual(a.read_bytes(), original)
        self.assertEqual(Path(result["pre_restore"]).read_bytes(), edited)
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)
        self.assertAlmostEqual(sketch.getDatum(3), 10.0)
        self.assertFalse(apply_optimum.marker_path(a).exists())

    def test_model_drift_checked_against_newest_apply(self):
        a, sketch, doc = self.make_original("A")
        self.two_applies(a, doc)
        plan = apply_optimum.restore_plan(a, self.appdata, self.backups,
                                          doc=doc, documents=[])
        self.assertEqual(plan["model_drift"], [])
        sketch.setDatum(1, 52.0)
        plan = apply_optimum.restore_plan(a, self.appdata, self.backups,
                                          doc=doc, documents=[])
        self.assertEqual(len(plan["model_drift"]), 1)
        self.assertIn("the apply set 55", plan["model_drift"][0])

    def test_injected_revert_failure_keeps_everything(self):
        a, sketch, doc = self.make_original("A")
        self.two_applies(a, doc)
        applied = a.read_bytes()
        marker = apply_optimum.marker_path(a).read_bytes()
        sketch.fail_on = 3  # index 1 is reverted first, then index 3 fails
        with self.assertRaises(apply_optimum.ApplyError) as ctx:
            self.restore(a, doc)
        self.assertIn("restore failed; nothing changed", str(ctx.exception))
        self.assertIn("model revert failed", str(ctx.exception))
        self.assertEqual(a.read_bytes(), applied)
        self.assertEqual(apply_optimum.marker_path(a).read_bytes(), marker)
        self.assertEqual([item["optimum_id"] for item in self.history(a)],
                         ["first", "second"])
        sketch.fail_on = None
        self.assertAlmostEqual(sketch.getDatum(1), 55.0)
        self.assertAlmostEqual(sketch.getDatum(3), 7.0)
        self.restore(a, doc)
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)
        self.assertAlmostEqual(sketch.getDatum(3), 10.0)

    def test_steps_one_undoes_only_the_newest(self):
        a, sketch, doc = self.make_original("A")
        self.apply_values(a, doc, {"Bamboo_OD": 50.0}, "first")
        first = a.read_bytes()
        self.apply_values(a, doc, {"Bamboo_OD": 55.0,
                                   "Bamboo_Wall_Thickness": 7.0}, "second")
        result = self.restore(a, doc, steps=1)
        self.assertEqual(a.read_bytes(), first)
        self.assertAlmostEqual(sketch.getDatum(1), 50.0)
        self.assertAlmostEqual(sketch.getDatum(3), 10.0)
        self.assertEqual(result["undone"], 1)
        self.assertEqual(result["remaining"], 1)
        self.assertTrue(result["message"].startswith("Reverted apply of "))
        self.assertEqual([item["optimum_id"] for item in self.history(a)],
                         ["first"])
        with self.assertRaises(apply_optimum.ApplyError):
            self.restore(a, doc, steps=0)

    def test_legacy_marker_then_apply_restores_to_legacy_backup(self):
        a, sketch, doc = self.make_original("A")
        self.backups.mkdir(parents=True)
        original = a.read_bytes()
        backup = self.backups / "study-20261101T100000Z.json"
        backup.write_bytes(original)
        legacy = {"schema": "optifem/apply/v1", "optimum_id": "old",
                  "study": str(a), "hash_before": apply_optimum.sha256_file(a),
                  "hash_after": apply_optimum.sha256_file(a),
                  "parameters": [], "backup": str(backup),
                  "model": {"ok": True, "document": doc.Name,
                            "parameters": []},
                  "applied_at": "2026-11-01T10:00:00Z"}
        apply_optimum.marker_path(a).write_text(json.dumps(legacy))
        self.apply_values(a, doc, {"Bamboo_OD": 50.0}, "new")
        self.assertTrue(self.history(a)[0]["legacy"])
        result = self.restore(a, doc)
        self.assertEqual(a.read_bytes(), original)
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)
        self.assertEqual(result["undone"], 2)
        self.assertIn("since 2026-11-01T10:00:00Z", result["message"])
        self.assertFalse(apply_optimum.marker_path(a).exists())

    def test_dialog_shows_original_values_and_count(self):
        a, _sketch, doc = self.make_original("A")
        self.two_applies(a, doc)
        plan = apply_optimum.restore_plan(a, self.appdata, self.backups,
                                          doc=doc, documents=[])
        text = restore_dialog.describe(plan)
        self.assertIn("undo 2 applies since %s" % plan["first_applied_at"],
                      text)
        self.assertIn("Bamboo_OD: 55 -> 60 mm", text)
        self.assertIn("Bamboo_Wall_Thickness: 7 -> 10 mm", text)
        self.assertIn("Sketch.c1: 55 -> 60", text)
        self.assertIn("Sketch.c3: 7 -> 10", text)
        self.assertIn("Document doc_A", text)
        self.assertIn("(current -> original)", text)


class TestModelNotes(RestoreOriginalBase):
    def test_restore_reports_pre_existing_problem_and_succeeds(self):
        a, sketch, doc = self.make_original("A")
        original = a.read_bytes()
        first = self.apply_values(a, doc, {"Bamboo_OD": 53.0}, "t210")
        self.assertIsNone(first["model_note"])  # valid at the optimum
        baseline = self.history(a)[0]["geometry_baseline"]
        self.assertIs(baseline["Pad001"]["shape_valid"], False)
        self.assertEqual(baseline["Pad001"]["body_label"],
                         "Hardwood_Connector")
        self.apply_values(a, doc, {"Bamboo_OD": 58.0}, "second")
        result = self.restore(a, doc)
        self.assertEqual(a.read_bytes(), original)
        self.assertTrue(result["model"]["ok"], result["model"])
        note = result["model_note"]
        self.assertTrue(note.startswith(
            "Model note: Hardwood_Connector (Pad001) shape is invalid at "
            "these values"), note)
        self.assertIn("this comes from the CAD model, not OptiFEM", note)
        self.assertIn("makeElementFace", note)
        warnings = result["geometry"]["warnings"]
        self.assertTrue(all(item["pre_existing"] for item in warnings))
        self.assertTrue(all(item["baseline_confirmed"] for item in warnings))
        self.assertEqual(sorted(item["object"] for item in warnings),
                         ["Body001", "Pad001"])
        log = apply_optimum.log_path(self.appdata).read_text()
        self.assertIn("restore Model note: Hardwood_Connector (Pad001)", log)

    def test_apply_with_pre_existing_problem_carries_note(self):
        a, _sketch, doc = self.make_original("A", pad_valid=lambda s: False)
        result = self.apply_values(a, doc, {"Bamboo_OD": 53.0}, "t210")
        self.assertTrue(result["model"]["ok"], result["model"])
        self.assertIn("Hardwood_Connector (Pad001) shape is invalid",
                      result["model_note"])
        log = apply_optimum.log_path(self.appdata).read_text()
        self.assertIn("apply Model note:", log)

    def test_no_note_for_a_clean_model(self):
        a, _sketch, doc = self.make_original("A", pad_valid=lambda s: True)
        self.apply_values(a, doc, {"Bamboo_OD": 53.0}, "t210")
        result = self.restore(a, doc)
        self.assertIsNone(result["model_note"])
        self.assertEqual(result["model_notes"], [])

    def test_note_wording_helpers(self):
        warnings = [
            {"object": "Pad001", "pre_existing": True,
             "problem": "shape is invalid", "label": "Internal",
             "body": "Body001", "body_label": "Hardwood_Connector"},
            {"object": "Body001", "pre_existing": True,
             "problem": "shape is invalid", "label": "Hardwood_Connector",
             "body": "Body001", "body_label": "Hardwood_Connector"},
            {"object": "Loose", "pre_existing": True,
             "problem": "object is in an error state", "label": "Bracket"},
            {"object": "Sketch", "message": "solve failed"},
        ]
        notes = geometry_check.model_notes(warnings)
        self.assertEqual([item["display"] for item in notes],
                         ["Hardwood_Connector (Pad001)", "Bracket (Loose)"])
        text = geometry_check.note_text(notes)
        self.assertEqual(
            text,
            "Model note: Hardwood_Connector (Pad001) shape is invalid; "
            "Bracket (Loose) is in an error state at these values "
            "— this comes from the CAD model, not OptiFEM; FreeCAD may "
            "print makeElementFace warnings in the Report view.")
        self.assertIsNone(geometry_check.note_text([]))

    def test_no_gui_string_says_restore_previous_study(self):
        root = ROOT / "Mod" / "OptiFEM"
        hits = [str(path) for path in root.rglob("*.py")
                if "Restore previous study" in path.read_text(
                    encoding="utf-8", errors="replace")]
        self.assertEqual(hits, [])


@unittest.skipUnless(_qt_available(), "Qt bindings not available (host); "
                     "runs in the snap --unit/--all")
class TestRunWidgetRestoreOriginal(FakeMeminfoMixin, RestoreOriginalBase):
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
        from OptiFEM.gui import run_widget
        modules = {id(apply_optimum): apply_optimum,
                   id(run_widget.apply_optimum): run_widget.apply_optimum}
        for module in modules.values():
            for name, value in (("backup_dir", self.backups),
                                ("log_path", self.tmp / "apply.log")):
                item = mock.patch.object(module, name, return_value=value)
                item.start()
                self.addCleanup(item.stop)
        self.modules = list(modules.values())
        self.widgets = []

    def tearDown(self):
        for widget in self.widgets:
            widget.timer.stop()
            widget.watch_timer.stop()
            widget.widget.deleteLater()

    def open_documents(self, docs):
        for module in self.modules:
            item = mock.patch.object(module, "_open_documents",
                                     return_value=list(docs))
            item.start()
            self.addCleanup(item.stop)

    def build(self, path, confirm):
        from OptiFEM.gui import run_widget
        widget = run_widget.Run.create(
            None, path, path.parent / "run",
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kwargs: (4242, ["stub"]),
            restore_confirm=confirm, panel_refresh=lambda p, skip=None: [])
        widget._offer_save = lambda doc: False
        self.widgets.append(widget)
        return widget

    def test_label_dialog_rows_and_model_note(self):
        a, sketch, doc = self.make_original("A")
        original = a.read_bytes()
        self.apply_values(a, doc, {"Bamboo_OD": 53.0}, "t210")
        self.apply_values(a, doc, {"Bamboo_OD": 58.0,
                                   "Bamboo_Wall_Thickness": 7.0}, "second")
        self.open_documents([doc])
        seen = []
        widget = self.build(a, lambda plan: seen.append(plan) or True)
        self.assertEqual(widget.restore_button.text(),
                         "Restore original parameters")
        self.assertTrue(widget.restore_button.isEnabled())
        self.assertIn("undoes 2 applies since",
                      widget.restore_button.toolTip())
        self.assertTrue(widget.model_note_label.isHidden())

        self.assertTrue(widget.restore_study())
        text = restore_dialog.describe(seen[0])
        self.assertIn("Bamboo_OD: 58 -> 60 mm", text)
        self.assertIn("Bamboo_Wall_Thickness: 7 -> 10 mm", text)
        self.assertIn("Sketch.c1: 58 -> 60", text)
        self.assertEqual(a.read_bytes(), original)
        self.assertAlmostEqual(sketch.getDatum(1), 60.0)
        self.assertAlmostEqual(sketch.getDatum(3), 10.0)
        self.assertTrue(widget.status_label.text().startswith(
            "Restored original parameters (undid 2 applies since "))
        self.assertEqual(widget.failure_label.text(), "None")
        self.assertFalse(widget.model_note_label.isHidden())
        self.assertIn("Hardwood_Connector (Pad001) shape is invalid",
                      widget.model_note_label.text())
        self.assertIn("a06000", widget.model_note_label.styleSheet())
        self.assertNotIn("Model note", widget.failure_label.text())
        self.assertFalse(widget.restore_button.isEnabled())
        log = (self.tmp / "apply.log").read_text()
        self.assertIn("restore shown: Model note:", log)

    def test_apply_result_note_is_shown(self):
        a, _sketch, _doc = self.make_original("A")
        widget = self.build(a, lambda plan: True)
        text = widget._show_model_note(
            {"model_note": "Model note: X (Pad001) shape is invalid"}, "apply")
        self.assertEqual(widget.model_note_label.text(), text)
        self.assertFalse(widget.model_note_label.isHidden())
        widget._show_model_note({"model_note": None}, "apply")
        self.assertTrue(widget.model_note_label.isHidden())


if __name__ == "__main__":
    unittest.main()
