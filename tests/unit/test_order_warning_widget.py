"""T-230 (G-100), offscreen Qt: the Run tab shows a visible warning when a
sample ran another element order than requested, and the Mesh panel hints
at earlier order-2 fallbacks and at the memory cost of order 2 with contacts
(T-231: order 2 runs with contacts)."""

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

from OptiFEM.core import mesh_advisor, mesh_settings  # noqa: E402
from tests.unit.test_run_tab import study as make_study, write_study  # noqa: E402
from tests.unit.test_mesh_panel import BBOX, _qt_available  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402

WARNING = "order 2 requested; 1 of 2 samples ran order 1: high-order Jacobian"


def result(actual):
    return {"status": "ok", "wall_s": 3.0,
            "mesh": {"nodes": 10, "elements": 5, "mesh_order": actual,
                     "mesh_order_requested": 2,
                     "fallback_reason": "" if actual == 2 else "high-order Jacobian"},
            "results": {"max_stress_mpa": 1.0, "max_displacement_mm": 0.1}}


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestOrderWarningWidget(FakeMeminfoMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t230-widget-"))
        self.widget = None
        self.payload = None
        mesh_settings.clear_override()

    def tearDown(self):
        if self.widget is not None:
            self.widget.timer.stop()
            self.widget.watch_timer.stop()
            self.widget.widget.deleteLater()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self, study):
        path = write_study(self.tmp, study)
        from OptiFEM.gui import run_widget
        self.widget = run_widget.Run.create(
            None, path, self.tmp / "run",
            status_fn=lambda workdir, runner=None: self.payload,
            launcher=lambda *args, **kwargs: (4242, ["stub"]),
            mesh_confirm=lambda plan, advice: (True, True),
            mesh_bbox=lambda study, path: dict(BBOX),
            panel_refresh=lambda *args, **kwargs: [])
        return self.widget

    def add_results(self, orders):
        for index, actual in enumerate(orders):
            run = self.tmp / "run" / "variants" / ("v%d" % index) / "run"
            run.mkdir(parents=True, exist_ok=True)
            (run / "result.json").write_text(json.dumps(result(actual)))

    def test_warning_label_shows_and_hides(self):
        widget = self.build(make_study())
        self.assertFalse(widget.order_warning_label.isVisibleTo(widget.widget))
        widget.show_order_warning(WARNING)
        self.assertTrue(widget.order_warning_label.isVisibleTo(widget.widget))
        self.assertEqual(widget.order_warning_label.text(), "WARNING mesh: " + WARNING)
        widget.show_order_warning("")
        self.assertFalse(widget.order_warning_label.isVisibleTo(widget.widget))

    def test_poll_of_a_finished_run_shows_the_warning(self):
        widget = self.build(make_study())
        self.add_results([2, 1])
        (self.tmp / "run" / "summary.json").write_text(
            json.dumps({"completed": 2, "samples": 2}))
        self.payload = {"state": "done", "done": 2, "total": 2, "failed": 0}
        widget.pid = None
        widget.poll()
        self.assertTrue(widget.order_warning_label.isVisibleTo(widget.widget))
        self.assertIn(WARNING, widget.order_warning_label.text())

    def test_poll_of_a_live_run_uses_the_status_payload(self):
        widget = self.build(make_study())
        orders = mesh_advisor.order_outcome([result(2), result(1)])
        self.payload = {"state": "running", "done": 2, "total": 4, "failed": 0,
                        "alive": True, "mesh_orders": orders,
                        "progress": {"total": 4, "done": 2, "workers": 2,
                                     "phase": "campaign"}}
        widget.poll()
        self.assertIn(WARNING, widget.order_warning_label.text())

    def test_mesh_panel_hint_after_an_earlier_fallback(self):
        self.add_results([1])
        payload = make_study()
        payload["mesh"] = {"size": 8.0, "order": 2}
        widget = self.build(payload)
        widget.load_mesh(force=True)
        self.assertTrue(widget.mesh_warning_label.isVisibleTo(widget.widget))
        self.assertIn("order 2 failed for this study before",
                      widget.mesh_warning_label.text().lower())

    def test_mesh_panel_order2_with_contacts_is_available_and_memory_heavy(self):
        payload = make_study()
        payload["contacts"] = {"pairs": [{"a": "Pad", "b": "Base",
                                          "face_a": "Face1", "face_b": "Face2"}],
                               "overrides": []}
        widget = self.build(payload)
        widget.mesh_order_combo.setCurrentIndex(widget.mesh_order_combo.findData(1))
        self.assertNotIn("contacts", widget.mesh_warning_label.text())
        widget.mesh_order_combo.setCurrentIndex(widget.mesh_order_combo.findData(2))
        text = widget.mesh_warning_label.text()
        self.assertIn("C3D10", text)
        # T-231 (G-111): no 'cannot run' limitation any more.
        self.assertIn("available but memory-heavy", text)
        self.assertNotIn("does not support", text)
        self.assertNotIn("fail at contact resolution", text)
        self.assertTrue(widget.mesh_warning_label.isVisibleTo(widget.widget))


if __name__ == "__main__":
    unittest.main()
