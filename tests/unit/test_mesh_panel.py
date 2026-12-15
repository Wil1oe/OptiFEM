"""T-222 (F-02): Run tab Mesh group, offscreen: prefill with and without a mesh
key, Use recommended, live estimate, Apply refused without acknowledgement,
the stale banner and the Report refusal."""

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

from OptiFEM.core import mesh_apply, mesh_settings, study_db  # noqa: E402
from tests.unit.test_run_tab import study as make_study, write_study  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402  (T-224)


def _qt_available():
    try:
        import PySide6  # noqa: F401
        return True
    except Exception:
        try:
            import PySide2  # noqa: F401
            return True
        except Exception:
            return False


BBOX = {"diag_mm": 150.0, "extents_mm": [60.0, 60.0, 128.0],
        "min_extent_mm": 20.0, "volume_mm3": 300000.0, "parts": ["Pad"]}


def add_results(workdir, mesh, elements=4000, wall=4.0, volume=300000.0, count=2):
    """A finished campaign in workdir computed with `mesh`."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    store = study_db.RunStore(workdir / "study.db")
    for index in range(count):
        values = {"Length": 10.0 + index, "Width": 5.0}
        store.enqueue(values)
        row = store.get(study_db.canonical_hash(values))
        variant = workdir / "variants" / row["param_hash"][:16]
        (variant / "run").mkdir(parents=True, exist_ok=True)
        (variant / "job.json").write_text(json.dumps({"mesh": dict(mesh)}))
        result = variant / "run" / "result.json"
        result.write_text(json.dumps({
            "status": "ok", "wall_s": wall,
            "mesh": {"elements": elements, "nodes": elements // 3,
                     "mesh_order": mesh["order"]},
            "results": {"mass_cad_volumes_mm3": {"Pad": volume}}}))
        store.finish(row["run_id"], "done", result_path=str(result), wall_time=wall)
    store.close()
    (workdir / "summary.json").write_text(json.dumps({"mesh": dict(mesh)}))
    (workdir / "optimization.json").write_text(json.dumps({
        "schema": "optifem/optimization/v1", "status": "passed",
        "mesh": dict(mesh), "chosen": {"values": {"Length": 12.0, "Width": 6.0},
                                       "mass_kg": 0.1, "max_stress_mpa": 1.0,
                                       "max_displacement_mm": 0.1},
        "pareto": [], "fea": {}}))


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestMeshPanel(FakeMeminfoMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        # T-231: the mixin's fake meminfo must apply (it was overridden
        # without super(); since the panel now caps the recommendation by RAM
        # from the model volume too, the real machine's RAM leaked in).
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="t222-panel-"))
        self.widget = None
        self.confirms = []
        mesh_settings.clear_override()

    def tearDown(self):
        if self.widget is not None:
            self.widget.timer.stop()
            self.widget.watch_timer.stop()
            self.widget.widget.deleteLater()
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def build(self, payload, answer=(True, False)):
        self.path = write_study(self.tmp, payload)
        from OptiFEM.gui import run_widget

        def confirm(plan, advice):
            self.confirms.append(plan)
            return answer

        self.widget = run_widget.Run.create(
            None, self.path, self.tmp / "run",
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kwargs: (4242, ["stub"]),
            mesh_confirm=confirm, mesh_bbox=lambda study, path: dict(BBOX),
            panel_refresh=lambda *args, **kwargs: [])
        return self.widget

    def without_mesh(self):
        payload = make_study()
        payload.pop("mesh")
        return payload

    def test_prefill_without_a_mesh_key_shows_the_default(self):
        widget = self.build(self.without_mesh())
        self.assertEqual(widget.mesh_values(), {"size": 8.0, "order": 1})
        self.assertIn("default: 8 mm, order 1", widget.mesh_estimate_label.toolTip())
        self.assertFalse(widget.mesh_apply_button.isEnabled())
        self.assertFalse(widget.mesh_revert_button.isEnabled())
        self.assertIn("verify: 5.333 mm, order 1", widget.mesh_estimate_label.toolTip())
        self.assertIn("Recommended: 3 mm (bbox diagonal 150 mm / 50)",
                      widget.mesh_estimate_label.toolTip())
        self.assertIn("run a pilot", widget.mesh_estimate_label.toolTip())
        self.assertIn("heuristic", widget.mesh_estimate_label.toolTip())
        self.assertIn("singularities", widget.mesh_estimate_label.toolTip())

    def test_prefill_with_a_mesh_key(self):
        payload = make_study()
        payload["mesh"] = {"size": 3.5, "order": 2}
        widget = self.build(payload)
        self.assertEqual(widget.mesh_values(), {"size": 3.5, "order": 2})
        self.assertIn("study.json: 3.5 mm, order 2", widget.mesh_estimate_label.toolTip())
        self.assertTrue(widget.mesh_revert_button.isEnabled())
        self.assertIn("(bbox diagonal 150 mm / 40)", widget.mesh_estimate_label.toolTip())

    def test_use_recommended_fills_the_spin_and_enables_apply(self):
        widget = self.build(self.without_mesh())
        self.assertEqual(widget.use_recommended_mesh(), 3.0)
        self.assertEqual(widget.mesh_size_spin.value(), 3.0)
        self.assertTrue(widget.mesh_apply_button.isEnabled())
        widget.mesh_size_spin.setValue(8.0)
        self.assertFalse(widget.mesh_apply_button.isEnabled())

    def test_estimate_updates_live(self):
        add_results(self.tmp / "run", {"size": 8.0, "order": 1})
        widget = self.build(self.without_mesh())
        first = widget.mesh_estimate_label.toolTip()
        # T-232: the estimate is for the largest design in the ranges.
        self.assertIn("Estimate (largest design): ~", first)
        self.assertIn("(base, ~", first)
        # T-234: one compact visible line.
        self.assertIn("(largest design ", widget.mesh_estimate_label.text())
        self.assertNotIn("\n", widget.mesh_estimate_label.text())
        elements_8 = widget.mesh_advice["estimate"]["elements"]
        widget.mesh_size_spin.setValue(4.0)
        self.assertNotEqual(widget.mesh_estimate_label.toolTip(), first)
        self.assertEqual(widget.mesh_advice["estimate"]["elements"], elements_8 * 8)
        widget.mesh_order_combo.setCurrentIndex(widget.mesh_order_combo.findData(2))
        self.assertEqual(widget.mesh_advice["estimate"]["order_factor"], 8.0)
        self.assertIn("verify: 2.667 mm, order 2", widget.mesh_estimate_label.toolTip())
        widget.workers_spin.setValue(1)
        widget.samples_spin.setValue(400)
        self.assertIn("400 samples, 1 workers", widget.mesh_estimate_label.toolTip())
        self.assertTrue(widget.mesh_warning_label.isVisibleTo(widget.widget))
        self.assertIn("30 min", widget.mesh_warning_label.text())

    def test_apply_without_acknowledge_is_refused_when_results_exist(self):
        add_results(self.tmp / "run", {"size": 8.0, "order": 1})
        widget = self.build(self.without_mesh(), answer=(True, False))
        before = self.path.read_bytes()
        widget.mesh_size_spin.setValue(4.0)
        self.assertIsNone(widget.apply_mesh_now())
        self.assertTrue(self.confirms[-1]["needs_ack"])
        self.assertIn("refused", widget.failure_label.text())
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(widget.mesh_banner.isVisibleTo(widget.widget))

    def test_acknowledged_apply_writes_marks_stale_and_blocks_report(self):
        add_results(self.tmp / "run", {"size": 8.0, "order": 1})
        widget = self.build(self.without_mesh(), answer=(True, True))
        widget.mesh_size_spin.setValue(4.0)
        widget.mesh_order_combo.setCurrentIndex(widget.mesh_order_combo.findData(2))
        result = widget.apply_mesh_now()
        self.assertTrue(result["changed"])
        self.assertEqual(json.loads(self.path.read_text())["mesh"],
                         {"size": 4.0, "order": 2})
        self.assertTrue(Path(result["log"]).is_file())
        self.assertIn("study.json: 4 mm, order 2", widget.mesh_estimate_label.toolTip())
        self.assertFalse(widget.mesh_apply_button.isEnabled())
        self.assertTrue(widget.mesh_banner.isVisibleTo(widget.widget))
        self.assertEqual(widget.mesh_banner.text(),
                         "Results were computed with mesh 8 mm, order 1; study now "
                         "uses mesh 4 mm, order 2 — re-run required")
        self.assertFalse(widget.report_now())
        self.assertIn("Report refused", widget.failure_label.text())
        self.assertTrue(any("mesh" in reason for reason in widget._apply_reasons()))
        self.assertFalse(widget.apply_button.isEnabled())
        # A completed run with the new mesh clears the banner.
        add_results(self.tmp / "run2", {"size": 4.0, "order": 2})
        for name in ("summary.json", "optimization.json"):
            shutil.copy2(self.tmp / "run2" / name, self.tmp / "run" / name)
        widget.refresh_results()
        self.assertFalse(widget.mesh_banner.isVisibleTo(widget.widget))

    def test_revert_to_default(self):
        payload = make_study()
        payload["mesh"] = {"size": 3.5, "order": 2}
        widget = self.build(payload, answer=(True, False))
        result = widget.revert_mesh_now()
        self.assertTrue(result["changed"])
        self.assertNotIn("mesh", json.loads(self.path.read_text()))
        self.assertEqual(widget.mesh_values(), {"size": 8.0, "order": 1})
        self.assertFalse(widget.mesh_revert_button.isEnabled())

    def test_dialog_needs_the_checkbox_when_stale(self):
        from OptiFEM.ui import mesh_dialog
        add_results(self.tmp / "run", {"size": 8.0, "order": 1})
        self.path = write_study(self.tmp, self.without_mesh())
        plan = mesh_apply.plan(self.path, {"size": 4.0, "order": 2}, self.tmp / "run")
        built = mesh_dialog.build(None, plan)
        self.assertIsNotNone(built["ack"])
        self.assertFalse(built["accept"].isEnabled())
        built["ack"].setChecked(True)
        self.assertTrue(built["accept"].isEnabled())
        self.assertIn("re-run required", built["label"].text())
        built["dialog"].deleteLater()
        quiet = mesh_apply.plan(self.path, {"size": 4.0, "order": 2}, self.tmp / "none")
        built = mesh_dialog.build(None, quiet)
        self.assertIsNone(built["ack"])
        self.assertTrue(built["accept"].isEnabled())
        built["dialog"].deleteLater()


class TestDialogText(unittest.TestCase):
    def test_describe_without_qt(self):
        from OptiFEM.ui import mesh_dialog
        plan = {"from": {"size": 8.0, "order": 1}, "to": {"size": 4.0, "order": 2},
                "verify_mesh": {"size": 2.667, "order": 1}, "needs_ack": True,
                "message": "Results were computed with mesh 8 mm, order 1; study "
                           "now uses mesh 4 mm, order 2 — re-run required"}
        text = mesh_dialog.describe(plan)
        self.assertIn("Current: 8 mm, order 1", text)
        self.assertIn("New: 4 mm, order 2", text)
        self.assertIn("Verify mesh: 2.667 mm, order 1", text)
        self.assertIn("re-run required", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
