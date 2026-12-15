"""T-234: decluttered Run tab. Pure wording helpers (host) and the offscreen
layout: groups, collapsed Advanced with persisted state, hints and warnings
shown only when they apply, and the one-line limits/ETA info line."""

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
from OptiFEM.gui import run_tab as logic  # noqa: E402
from tests.unit.test_run_tab import study as make_study, write_study  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402

DOT = chr(0x00B7)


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


class TestCompactText(unittest.TestCase):
    def test_eta_is_short_and_empty_when_unknown(self):
        self.assertEqual(logic.compact_eta("ETA: n/a (needs a passing pilot)"), "")
        self.assertEqual(logic.compact_eta("ETA: n/a (pilot running)"), "")
        self.assertEqual(logic.compact_eta("ETA unavailable: pilot wall time missing"), "")
        self.assertEqual(logic.compact_eta(
            "ETA: 0:25:13 (pilot 0:03:49, 24 samples, 4 workers, x1.10)"), "ETA ~25 min")
        self.assertEqual(logic.compact_eta("ETA: 1:12:00 (pilot x)"), "ETA ~1.2 h")
        self.assertEqual(logic.compact_eta("ETA: 0:00:20 (pilot x)"), "ETA <1 min")
        self.assertEqual(logic.compact_eta(
            "Time remaining: ~3 min left (median 1 min/sample of the last 3 "
            "finished, 2 worker(s))"), "~3 min left")
        self.assertEqual(logic.compact_eta(
            "Time remaining: n/a (export has no sample count; elapsed 0:01:00)"), "")

    def test_reason_drops_paths(self):
        self.assertEqual(logic.compact_reason(
            "Pilot passed (229.2 s) from /a/b/run/result.json"), "Pilot passed (229.2 s)")
        self.assertEqual(logic.compact_reason(
            "Pilot finished but wrote no result; see the log at /a/run.log"),
            "Pilot finished but wrote no result")
        self.assertIn("pilot result not found", logic.compact_reason(
            "Campaign/Optimize need a passing pilot for this study: pilot result "
            "not found in run/pilot-x; run/variants"))
        self.assertEqual(logic.compact_reason("pilot running (pid 7)"),
                         "pilot running (pid 7)")

    def test_warning_is_one_short_line(self):
        text = ("Projected memory 10.4 GB (4 worker(s) x 2.6 GB) exceeds the 5.1 GB "
                "available after a 2.2 GB reserve (MemAvailable 7.3 GB; estimate)")
        self.assertEqual(logic.compact_warning(text),
                         "Projected memory 10.4 GB exceeds the 5.1 GB available "
                         "after a 2.2 GB reserve")
        short = logic.compact_warning(mesh_advisor.ORDER2_CONTACTS_TEXT)
        self.assertIn("(C3D10)", short)
        self.assertIn("memory-heavy", short)
        self.assertNotIn("check the memory estimate", short)
        self.assertTrue(short.startswith("Order 2"))

    def test_timeout_short_only_when_shorter(self):
        est = {"time_per_run_s": 14 * 60}
        short, full = logic.timeout_short(10 * 60, est)
        self.assertIn("~14 min", short)
        self.assertEqual(short.count("."), 1)
        self.assertIn("timeout 10 min is shorter", full)
        self.assertEqual(logic.timeout_short(20 * 60, est), ("", ""))
        self.assertEqual(logic.timeout_short(10 * 60, None), ("", ""))

    def test_advisor_pending_and_short(self):
        advisor = logic.sampling_advisor(make_study())
        self.assertFalse(logic.advisor_pending(None, 24, 1, "direct"))
        low = advisor["samples"][0]
        pareto = advisor["min_pareto_points"]
        selection = advisor.get("recommend_selection") or "surrogate"
        self.assertFalse(logic.advisor_pending(advisor, low, pareto, selection))
        self.assertTrue(logic.advisor_pending(advisor, low - 1, pareto, selection))
        self.assertTrue(logic.advisor_pending(advisor, low, pareto + 1, selection))
        contact = dict(advisor, recommend_selection="direct")
        self.assertTrue(logic.advisor_pending(contact, low, pareto, "surrogate"))
        text = logic.advisor_short(contact)
        self.assertTrue(text.startswith("Suggested: "))
        self.assertIn(DOT, text)
        self.assertIn("Direct", text)
        self.assertNotIn("min_pareto_points", text)

    def test_estimate_short_line(self):
        self.assertEqual(mesh_advisor.estimate_short(None), "No estimate yet: run a pilot")
        est = {"available": True, "elements": 16353, "memory_bytes": 2.6 * 1024 ** 3,
               "time_per_run_s": 270.0,
               "design_range": {"base_elements": 5047,
                                "base_memory_bytes": 1.0 * 1024 ** 3,
                                "largest_memory_bytes": 2.6 * 1024 ** 3}}
        line = mesh_advisor.estimate_short(est)
        self.assertEqual(line, "%s 5.0k elements %s 1.0 GB/run (largest design 2.6 GB) "
                               "%s ~4 min/run" % (chr(0x2248), DOT, DOT))
        est.pop("design_range")
        est["time_per_run_s"] = None
        self.assertEqual(mesh_advisor.estimate_short(est),
                         "%s 16.4k elements %s 2.6 GB/run" % (chr(0x2248), DOT))

    def test_short_order_labels(self):
        self.assertEqual(mesh_settings.ORDER_LABELS,
                         {1: "Linear (C3D4)", 2: "Quadratic (C3D10)"})

    def test_advanced_state_is_whitelisted(self):
        tmp = Path(tempfile.mkdtemp(prefix="t234-"))
        try:
            path = write_study(tmp, make_study())
            logic.save_ui_settings(path, {"samples": 24, "advanced_open": True,
                                          "not_a_key": 1})
            saved = logic.load_ui_settings(path)
            self.assertTrue(saved["advanced_open"])
            self.assertNotIn("not_a_key", saved)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestCompactLayout(FakeMeminfoMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.QtWidgets = QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="t234-widget-"))
        self.widgets = []
        mesh_settings.clear_override()

    def tearDown(self):
        for widget in self.widgets:
            widget.timer.stop()
            widget.watch_timer.stop()
            widget._settings_timer.stop()
            widget.widget.deleteLater()
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def build(self, payload=None, cores=12):
        if payload is not None or not hasattr(self, "path"):
            self.path = write_study(self.tmp, payload or make_study())
        from OptiFEM.gui import run_widget
        widget = run_widget.Run.create(
            None, self.path, self.tmp / "run",
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kwargs: (4242, ["stub"]),
            mesh_confirm=lambda plan, advice: (True, False),
            mesh_bbox=lambda study, path: None,
            panel_refresh=lambda *args, **kwargs: [], cores=cores)
        self.widgets.append(widget)
        return widget

    def visible(self, widget, child):
        return child.isVisibleTo(widget.widget)

    def test_groups_and_their_widgets(self):
        widget = self.build()
        titles = [box.title() for box in
                  widget.widget.findChildren(self.QtWidgets.QGroupBox)]
        for title in ("Preflight", "Run", "Sampling", "Compute", "Mesh",
                      "Controls", "Status", "Results", "Failures"):
            self.assertIn(title, titles)
        self.assertNotIn("Settings", titles)
        self.assertNotIn("Run mode", titles)
        for name in ("mode_buttons", "chain_check", "strategy_combo", "samples_spin",
                     "selection_combo", "advisor_label", "advisor_apply",
                     "workers_spin", "threads_spin", "threads_recommended_button",
                     "threads_hint_label", "timeout_spin", "timeout_hint_label",
                     "mesh_size_spin", "mesh_order_combo", "mesh_recommend_button",
                     "mesh_apply_button", "mesh_revert_button", "mesh_estimate_label",
                     "mesh_warning_label", "order_warning_label", "advanced_button",
                     "advanced_box", "seed_spin", "pareto_spin", "dry_check",
                     "paraview_label", "limits_label", "eta_label"):
            self.assertTrue(hasattr(widget, name), name)
        self.assertEqual(widget.chain_check.text(), "Full chain")
        self.assertIn("export", widget.chain_check.toolTip())
        self.assertEqual(widget.mesh_order_combo.itemText(0), "Linear (C3D4)")
        self.assertEqual([widget.strategy_combo.itemData(i)
                          for i in range(widget.strategy_combo.count())],
                         list(logic.STRATEGIES))
        self.assertIn("study-ui-<strategy>.json", widget.strategy_combo.toolTip())

    def test_visible_labels_are_short_and_have_no_raw_keys(self):
        widget = self.build()
        QW = self.QtWidgets
        texts = []
        for form in widget.widget.findChildren(QW.QFormLayout):
            for row in range(form.rowCount()):
                item = form.itemAt(row, QW.QFormLayout.LabelRole)
                if item is not None and item.widget() is not None:
                    texts.append(item.widget().text())
        texts += [button.text() for button in widget.widget.findChildren(QW.QAbstractButton)
                  if button.text() and button not in (widget.restore_button,
                                                      # T-252: hub-fixed wording
                                                      widget.notify_check)]
        for text in texts:
            self.assertLessEqual(len(text.split()), 3, text)
            self.assertNotIn("_", text, text)
            self.assertNotIn(".json", text, text)
        self.assertIn("Pareto points", texts)

    def test_advanced_is_collapsed_by_default_and_persists(self):
        widget = self.build()
        self.assertFalse(widget.advanced_open())
        self.assertFalse(self.visible(widget, widget.advanced_box))
        self.assertFalse(self.visible(widget, widget.seed_spin))
        widget.advanced_button.click()
        self.assertTrue(widget.advanced_open())
        self.assertTrue(self.visible(widget, widget.pareto_spin))
        widget.flush_settings()
        saved = json.loads(logic.settings_path(self.path).read_text())
        self.assertTrue(saved["advanced_open"])
        again = self.build()
        self.assertTrue(again.advanced_open())
        self.assertTrue(self.visible(again, again.dry_check))
        again.set_advanced_open(False)
        again.flush_settings()
        self.assertFalse(logic.load_ui_settings(self.path)["advanced_open"])
        self.assertFalse(self.build().advanced_open())

    def test_settings_keys_unchanged(self):
        widget = self.build()
        self.assertEqual(set(widget.settings()),
                         {"mode", "samples", "selection", "workers", "seed",
                          "threads_per_worker", "min_pareto_points", "strategy",
                          "full_chain", "timeout_min", "dry_run"})
        widget.set_strategy("clamp")
        self.assertEqual(widget.settings()["strategy"], "clamp")

    def test_threads_usage_inline_and_styled(self):
        from OptiFEM.gui import run_widget
        widget = self.build()
        widget.workers_spin.setValue(2)
        widget.threads_spin.setValue(4)
        self.assertEqual(widget.threads_hint_label.text(), "8 / 12 cores")
        self.assertEqual(widget.threads_hint_label.styleSheet(), "")
        self.assertIn("leave 2 cores free", widget.threads_hint_label.toolTip())
        widget.threads_spin.setValue(6)  # 12 > cores - 2
        self.assertEqual(widget.threads_hint_label.text(), "12 / 12 cores")
        self.assertEqual(widget.threads_hint_label.styleSheet(), run_widget.NOTE_STYLE)
        widget.update_thread_limits(threads=8, workers=2)
        self.assertEqual(widget.threads_hint_label.styleSheet(), run_widget.ERROR_STYLE)
        self.assertIn("Over the limit", widget.threads_hint_label.text())

    def test_timeout_hint_only_when_shorter(self):
        widget = self.build()
        self.assertFalse(self.visible(widget, widget.timeout_hint_label))
        widget.mesh_advice = {"estimate": {"time_per_run_s": 40 * 60}}
        widget.timeout_spin.setValue(30)
        self.assertTrue(self.visible(widget, widget.timeout_hint_label))
        self.assertIn("~40 min", widget.timeout_hint_label.text())
        widget.timeout_spin.setValue(45)
        self.assertFalse(self.visible(widget, widget.timeout_hint_label))

    def test_mesh_line_and_warnings(self):
        payload = make_study()
        payload.pop("mesh", None)
        widget = self.build(payload)
        self.assertNotIn("\n", widget.mesh_estimate_label.text())
        tip = widget.mesh_estimate_label.toolTip()
        for part in ("Study mesh: default", "Recommended:", "accuracy band", "verify:"):
            self.assertIn(part, tip)
        self.assertFalse(self.visible(widget, widget.mesh_warning_label))
        widget.mesh_size_spin.setValue(0.5)  # below the 1 mm minimum: a warning
        self.assertTrue(self.visible(widget, widget.mesh_warning_label))
        for line in widget.mesh_warning_label.text().split("\n"):
            self.assertNotIn("WARN ", line)
        self.assertTrue(widget.mesh_warning_label.toolTip())
        widget.mesh_size_spin.setValue(8.0)
        widget.update_mesh_panel()
        warnings = (widget.mesh_advice or {}).get("warnings") or []
        self.assertEqual(self.visible(widget, widget.mesh_warning_label), bool(warnings))

    def test_order_fallback_warning_stays_visible(self):
        widget = self.build()
        self.assertFalse(self.visible(widget, widget.order_warning_label))
        widget.show_order_warning("order 2 requested; 1 of 2 samples ran order 1: x")
        self.assertTrue(self.visible(widget, widget.order_warning_label))
        self.assertTrue(self.visible(widget, widget.mesh_box))

    def test_info_line_limits_and_hidden_eta(self):
        widget = self.build()
        text = widget.limits_label.text()
        self.assertTrue(text.startswith("Limits "), text)
        self.assertIn(" mm %s " % DOT, text)
        self.assertTrue(text.endswith(" MPa"), text)
        self.assertEqual(widget.eta_label.text(), "")
        self.assertFalse(self.visible(widget, widget.eta_label))
        self.assertFalse(self.visible(widget, widget.eta_sep))
        self.assertNotIn("n/a", widget.limits_label.text())
        self.assertIn("needs a passing pilot", widget.limits_label.toolTip())
        run = self.tmp / "run" / "variants" / "abc" / "run"
        run.mkdir(parents=True)
        (run / "result.json").write_text(json.dumps({"status": "ok", "wall_s": 60.0}))
        widget._apply_pilot_gate()
        self.assertTrue(widget.eta_label.text().startswith("ETA ~"))
        self.assertTrue(self.visible(widget, widget.eta_label))
        self.assertIn("x1.10", widget.eta_label.toolTip())

    def test_advisor_line_only_with_a_suggestion(self):
        widget = self.build()
        widget.refresh_preflight()
        advisor = widget.advisor
        widget.samples_spin.setValue(max(advisor["samples"][0], 24))
        widget.pareto_spin.setValue(advisor["min_pareto_points"])
        if advisor.get("recommend_selection"):
            widget.selection_combo.setCurrentIndex(
                widget.selection_combo.findData(advisor["recommend_selection"]))
        self.assertFalse(self.visible(widget, widget.advisor_label))
        self.assertFalse(self.visible(widget, widget.advisor_apply))
        widget.pareto_spin.setValue(advisor["min_pareto_points"] + 1)
        self.assertTrue(self.visible(widget, widget.advisor_label))
        self.assertTrue(self.visible(widget, widget.advisor_apply))
        self.assertIn("Sampling advisor:", widget.advisor_label.toolTip())
        widget.advisor_apply.click()
        self.assertFalse(self.visible(widget, widget.advisor_apply))

    def test_joint_detail_only_when_informative(self):
        widget = self.build()
        self.assertEqual(widget.strategy(), "detailed")
        model = logic.joint_model(widget.study())
        pairs = len((widget.study().get("contacts") or {}).get("pairs") or [])
        expected = model != "detailed" or pairs == 0
        self.assertEqual(self.visible(widget, widget.joint_label), expected)
        widget.set_strategy("tie" if model != "tie" else "clamp")
        self.assertTrue(self.visible(widget, widget.joint_label))
        self.assertIn("Joint model:", widget.joint_label.text())

    def test_pilot_banner_hides_paths(self):
        widget = self.build()
        widget._set_banner("Pilot passed (7.0 s) from /x/y/result.json")
        self.assertEqual(widget.pilot_banner.text(), "Pilot passed (7.0 s)")
        self.assertIn("/x/y/result.json", widget.pilot_banner.toolTip())
        widget._set_banner("")
        self.assertFalse(self.visible(widget, widget.pilot_banner))

    def test_no_horizontal_scroll_at_dock_width(self):
        widget = self.build()
        self.assertLessEqual(widget.widget.minimumSizeHint().width(), 404)


if __name__ == "__main__":
    unittest.main()
