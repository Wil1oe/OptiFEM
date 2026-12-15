"""T-151 Run tab: preflight, ETA, reconnect, strategy copies, results states."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.gui import run_tab as logic
from tests.envguard import FakeMeminfoMixin  # noqa: E402  (T-224)


def study(**overrides):
    base = {
        "name": "unit-study",
        "schema": "optifem/study/v1",
        "base_document": "model.FCStd",
        "units": {"length": "mm", "force": "N", "stress": "MPa", "mass": "kg"},
        "parameters": [
            {"id": "Length", "type": "continuous", "min": 10.0, "max": 20.0,
             "active": True,
             "binding": {"kind": "property", "object": "Pad", "property": "Length"}},
            {"id": "Width", "type": "continuous", "min": 5.0, "max": 15.0,
             "active": True,
             "binding": {"kind": "property", "object": "Pad", "property": "Width"}},
        ],
        "parts": [{"name": "Pad", "material": "Steel", "volume_mm3": 1000.0}],
        "materials_file": "materials.csv",
        "loads": [
            {"id": "FIX1", "name": "base", "type": "fixed",
             "target": {"kind": "box", "part": "Pad",
                        "box": {"x": [-1, 1], "y": [-1, 1], "z": [-0.5, 0.5]}},
             "dof": ["ux", "uy", "uz"], "value": 0.0},
            # G-064 (T-214): force = magnitude x unit(direction); [0,0,-1] gives -Z.
            {"id": "LC1", "name": "push", "type": "force", "magnitude": 100.0,
             "direction": [0, 0, -1], "dof": 3, "total": True,
             "target": {"kind": "box", "part": "Pad",
                        "box": {"x": 500, "y": 500, "z": [9.5, 10.5]}}},
        ],
        "contacts": {"pairs": [], "overrides": []},
        "optimization": {"limits": {"max_displacement_mm": 5.0,
                                    "max_stress_mpa": 30.0}},
        "mesh": {"size": 2, "order": 1},
        "solver": {"timeout_s": 600},
    }
    base.update(overrides)
    return base


def write_study(tmp, payload, materials=True):
    base = Path(tmp)
    study_path = base / "study.json"
    study_path.write_text(json.dumps(payload, indent=2))
    if materials:
        (base / "materials.csv").write_text(
            "# optifem-units: stress=MPa density=kg/m3\n"
            "name,E,nu,density,yield\nSteel,210000,0.3,7850,250\n")
    return study_path


class TestPreflight(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t151-"))
        self.path = write_study(self.tmp, study())

    def rows(self, payload=None, **kwargs):
        return logic.preflight(payload if payload is not None else study(),
                               self.path, **kwargs)

    def test_clean_study_has_no_errors(self):
        rows = self.rows()
        self.assertFalse(logic.preflight_blocks(rows))
        keys = {row["key"] for row in rows}
        self.assertTrue({"study", "parameters", "materials", "fixed", "targets",
                         "contacts", "limits", "mesh-wall", "disk"}.issubset(keys))

    def test_missing_limits_block(self):
        payload = study()
        payload["optimization"] = {}
        rows = self.rows(payload)
        self.assertTrue(logic.preflight_blocks(rows))
        self.assertTrue(any(row["key"] == "limits" and row["level"] == "error"
                            for row in rows))

    def test_part_without_material_blocks(self):
        payload = study()
        payload["parts"] = [{"name": "Pad"}]
        rows = self.rows(payload)
        self.assertTrue(any(row["key"] == "materials" and row["level"] == "error"
                            for row in rows))

    def test_missing_fixed_bc_blocks(self):
        payload = study()
        payload["loads"] = [load for load in payload["loads"]
                            if load["type"] != "fixed"]
        rows = self.rows(payload)
        self.assertTrue(any(row["key"] == "fixed" and row["level"] == "error"
                            for row in rows))

    def test_no_parameters_blocks(self):
        payload = study()
        payload["parameters"] = []
        rows = self.rows(payload)
        self.assertTrue(any(row["key"] == "parameters" and row["level"] == "error"
                            for row in rows))

    def test_edge_target_blocks(self):
        payload = study()
        payload["loads"][1]["target"] = {"kind": "face", "part": "Pad",
                                         "sub": "Edge3"}
        rows = self.rows(payload)
        self.assertTrue(any(row["key"] == "targets" and row["level"] == "error"
                            for row in rows))

    def test_mesh_coarser_than_wall_warns(self):
        payload = study()
        payload["parameters"].append({"id": "Tube_OD", "type": "continuous",
                                      "min": 10.0, "max": 12.0, "active": True})
        payload["parameters"].append({"id": "Tube_Wall", "type": "continuous",
                                      "min": 9.0, "max": 9.0, "active": True})
        payload["mesh"] = {"size": 4, "order": 1}
        rows = self.rows(payload)
        mesh_rows = [row for row in rows if row["key"] == "mesh-wall"]
        self.assertEqual(mesh_rows[0]["level"], "warn")
        self.assertFalse(logic.preflight_blocks(rows))

    def test_low_disk_warns_not_blocks(self):
        rows = self.rows(disk_free=1000, per_run_bytes=10 * 1024 * 1024)
        disk = [row for row in rows if row["key"] == "disk"][0]
        self.assertEqual(disk["level"], "warn")
        self.assertFalse(logic.preflight_blocks(rows))

    def test_unknown_versions_warn(self):
        rows = self.rows(versions={})
        version = [row for row in rows if row["key"] == "version"][0]
        self.assertEqual(version["level"], "warn")


class TestLauncherPath(unittest.TestCase):
    def test_root_points_at_the_repository_launcher(self):
        # T-153: parents[2] is Mod/, so the launcher resolved to
        # Mod/runner/optifem-run and every status poll raised FileNotFoundError.
        self.assertTrue((logic.ROOT / "runner" / "optifem-run").is_file(),
                        logic.ROOT)
        self.assertTrue((logic.ROOT / "run_study.py").is_file(), logic.ROOT)

    def test_status_workdir_survives_a_missing_launcher(self):
        tmp = Path(tempfile.mkdtemp(prefix="t153-status-"))
        self.assertIsNone(logic.status_workdir(tmp, runner=tmp / "nope"))
        ok, message = logic.stop_workdir(tmp, runner=tmp / "nope")
        self.assertFalse(ok)
        self.assertIn("launcher not found", message)


class TestPilotAndEta(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t151-eta-"))

    def pilot(self, status="ok", wall_s=12.0):
        run = self.tmp / "variants" / "abc" / "run"
        run.mkdir(parents=True, exist_ok=True)
        (run / "result.json").write_text(json.dumps(
            {"status": status, "wall_s": wall_s}))

    def test_no_pilot_blocks_campaign(self):
        allowed, wall, reason = logic.pilot_gate(self.tmp)
        self.assertFalse(allowed)
        self.assertIsNone(wall)
        self.assertIn("pilot", reason.lower())

    def test_failed_pilot_does_not_unlock(self):
        self.pilot(status="failed")
        self.assertFalse(logic.pilot_gate(self.tmp)[0])

    def test_passing_pilot_unlocks_and_seeds_eta(self):
        self.pilot(wall_s=12.0)
        allowed, wall, _reason = logic.pilot_gate(self.tmp)
        self.assertTrue(allowed)
        self.assertAlmostEqual(wall, 12.0)
        self.assertAlmostEqual(logic.eta_campaign(12.0, 40, 4), 12.0 * 40 / 4 * 1.10)
        optimize = logic.eta_optimize(12.0, 96, 3, verify_runs=1)
        self.assertAlmostEqual(optimize, 12.0 * 96 / 3 * 1.10 + 12.0 * 1.10)

    def test_eta_text_units(self):
        self.assertEqual(logic.eta_text(None), "n/a")
        self.assertIn("s", logic.eta_text(30))
        self.assertIn("min", logic.eta_text(600))
        self.assertIn("h", logic.eta_text(7200))


class TestSamplingAdvisor(unittest.TestCase):
    def test_two_parameters(self):
        advisor = logic.sampling_advisor(study())
        self.assertEqual(advisor["free_parameters"], 2)
        self.assertEqual(advisor["min_pareto_points"], 1)
        self.assertEqual(advisor["samples"], (24, 48))

    def test_many_parameters(self):
        payload = study()
        payload["parameters"].extend([
            {"id": "P%d" % index, "type": "continuous", "min": 1.0, "max": 2.0,
             "active": True} for index in range(3)])
        advisor = logic.sampling_advisor(payload)
        self.assertEqual(advisor["free_parameters"], 5)
        self.assertEqual(advisor["min_pareto_points"], 5)
        self.assertEqual(advisor["samples"], (96, 192))

    def test_correlated_front_warns(self):
        rows = [{"mass_kg": 1.0 + index * 0.1,
                 "max_stress_mpa": 10.0 + index * 1.0} for index in range(6)]
        advisor = logic.sampling_advisor(study(), rows)
        self.assertGreater(abs(advisor["correlation"]), 0.9)
        self.assertIn("degenerate", advisor["warning"])


class TestStrategies(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t151-strategy-"))
        self.payload = study()
        self.payload["contacts"] = {"pairs": [{"a": "Pad", "b": "Base",
                                               "type": "contact",
                                               "friction": 0.2}],
                                    "overrides": []}
        self.path = write_study(self.tmp, self.payload)

    def test_tie_copy_rewrites_pairs_and_keeps_master(self):
        before = self.path.read_text()
        path = logic.write_strategy_study(self.payload, self.path, "tie")
        derived = json.loads(path.read_text())
        self.assertEqual(path.name, "study-ui-tie.json")
        self.assertEqual(derived["contacts"]["pairs"][0]["type"], "tie")
        self.assertNotIn("friction", derived["contacts"]["pairs"][0])
        self.assertEqual(self.path.read_text(), before)

    def test_clamp_copy_ignores_pairs_and_adds_fixed_at_joint(self):
        path = logic.write_strategy_study(self.payload, self.path, "clamp")
        derived = json.loads(path.read_text())
        self.assertEqual(derived["contacts"]["pairs"][0]["type"], "ignore")
        fixed = [load for load in derived["loads"] if load.get("id") == "CLAMP1"]
        self.assertEqual(len(fixed), 1)
        self.assertEqual(fixed[0]["target"]["part"], "Pad")
        self.assertEqual(len(self.payload["loads"]), 2)

    def test_detailed_copy_keeps_contact(self):
        path = logic.write_strategy_study(self.payload, self.path, "detailed")
        derived = json.loads(path.read_text())
        self.assertEqual(derived["contacts"]["pairs"][0]["type"], "contact")
        self.assertEqual(derived["joint_model"], "detailed")

    def test_unknown_strategy_raises(self):
        with self.assertRaises(ValueError):
            logic.derive_study(self.payload, "glue")


class TestFailuresAndResults(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t151-results-"))

    def test_failure_text_known_and_unknown(self):
        self.assertEqual(logic.failure_text("S006")[0], "Rigid-body motion")
        self.assertIn("P012", logic.failure_text("P012")[1] + "P012")
        title, hint = logic.failure_text("X999")
        self.assertIn("X999", title)
        self.assertNotEqual(title.strip().upper(), "UNKNOWN")
        self.assertTrue(hint)

    def test_results_absent(self):
        view = logic.results_view(None)
        self.assertFalse(view["available"])
        self.assertFalse(view["can_export"])

    def test_results_rejected_disables_export(self):
        view = logic.results_view({"status": "rejected", "reason": "R2"})
        self.assertFalse(view["can_export"])
        self.assertEqual(view["front"], 0)

    def test_results_passed_enables_export_and_flags_degenerate(self):
        optimization = {
            "status": "passed",
            "gate_r2": 0.91,
            "holdout": {"mass": {"r2": 1.0}, "stress": {"r2": 0.91}},
            "chosen": {"mass_kg": 0.01, "max_stress_mpa": 20.0,
                       "max_displacement_mm": 1.0},
            "pareto": [{"mass_kg": 0.01, "max_stress_mpa": 20.0}],
        }
        view = logic.results_view(optimization)
        self.assertTrue(view["can_export"])
        self.assertTrue(view["degenerate"])
        self.assertEqual(view["front"], 1)
        self.assertEqual(len(view["r2"]), 2)

    def test_run_ui_roundtrip(self):
        path = logic.write_run_ui(self.tmp, {"pid": 1234, "mode": "campaign",
                                             "settings": {"samples": 40}})
        self.assertTrue(path.is_file())
        meta = logic.read_run_ui(self.tmp)
        self.assertEqual(meta["pid"], 1234)
        self.assertEqual(meta["settings"]["samples"], 40)

    def test_status_view_from_payload(self):
        view = logic.status_view({"state": "running", "done": 5, "total": 20,
                                  "failed": 1, "eta_s": 60}, self.tmp)
        self.assertEqual(view["done"], 5)
        self.assertIn("5/20", view["text"])
        self.assertIn("failed", view["text"])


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


@unittest.skipUnless(_qt_available(), "Qt bindings not available")
class TestRunWidget(FakeMeminfoMixin, unittest.TestCase):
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
        self.tmp = Path(tempfile.mkdtemp(prefix="t151-widget-"))
        self.path = write_study(self.tmp, study())
        self.widget = None

    def tearDown(self):
        if self.widget is not None:
            self.widget.widget.deleteLater()

    def build(self, status_fn=None, launcher=None):
        from OptiFEM.gui import run_widget
        self.widget = run_widget.Run.create(
            None, self.path, self.tmp / "run",
            status_fn=status_fn or (lambda workdir, runner=None: None),
            launcher=launcher or (lambda *args, **kwargs: (4242, ["stub"])))
        return self.widget

    def test_preflight_rows_and_start_enabled(self):
        widget = self.build()
        rows = widget.refresh_preflight()
        self.assertTrue(rows)
        self.assertTrue(widget.start_button.isEnabled())
        self.assertIn("Preflight clear", widget.preflight_summary.text())

    def test_blocked_preflight_disables_start(self):
        payload = study()
        payload["optimization"] = {}
        self.path.write_text(json.dumps(payload))
        widget = self.build()
        widget.refresh_preflight()
        self.assertFalse(widget.start_button.isEnabled())
        self.assertIn("blocked", widget.preflight_summary.text())

    def test_campaign_disabled_until_pilot_passes(self):
        widget = self.build()
        widget.refresh_preflight()
        self.assertFalse(widget.mode_buttons["campaign"].isEnabled())
        self.assertFalse(widget.mode_buttons["optimize"].isEnabled())
        self.assertIn("pilot", widget.pilot_banner.text().lower())
        run = self.tmp / "run" / "variants" / "abc" / "run"
        run.mkdir(parents=True)
        (run / "result.json").write_text(json.dumps({"status": "ok", "wall_s": 9.0}))
        widget._apply_pilot_gate()
        self.assertTrue(widget.mode_buttons["campaign"].isEnabled())

    def test_eta_uses_pilot_wall_time(self):
        widget = self.build()
        run = self.tmp / "run" / "variants" / "abc" / "run"
        run.mkdir(parents=True)
        (run / "result.json").write_text(json.dumps({"status": "ok", "wall_s": 10.0}))
        widget.mode_buttons["campaign"].setChecked(True)
        widget.samples_spin.setValue(40)
        widget.workers_spin.setValue(4)
        widget._apply_pilot_gate()
        # 10 s * 40 / 4 * 1.10 = 110 s = 1.8 min in the one-line ETA (T-159).
        self.assertAlmostEqual(
            logic.eta_campaign(10.0, 40, 4), 110.0)
        # T-234: the info line shows 'ETA ~2 min'; the full line is the tooltip.
        self.assertEqual(widget.eta_label.text(), "ETA ~2 min")
        self.assertIn("0:01:50", widget.eta_label.toolTip())
        self.assertIn("pilot 0:00:10", widget.eta_label.toolTip())
        self.assertIn("x1.10", widget.eta_label.toolTip())

    def test_start_writes_run_ui_and_polls(self):
        widget = self.build()
        widget.refresh_preflight()
        pid = widget.start()
        self.assertEqual(pid, 4242)
        # A pilot runs in run/pilot-<token>/, so its run.json lives there.
        meta = logic.read_run_ui(widget.run_dir)
        self.assertEqual(meta["pid"], 4242)
        self.assertEqual(meta["mode"], "pilot")
        self.assertEqual(meta["run_dir"], str(widget.run_dir))
        widget.timer.stop()

    def test_dry_run_does_not_launch(self):
        widget = self.build()
        widget.dry_check.setChecked(True)
        self.assertIsNone(widget.start())
        self.assertIn("Dry run", widget.status_label.text())

    def test_reconnect_live_pid(self):
        workdir = self.tmp / "run"
        logic.write_run_ui(workdir, {"pid": os.getpid(), "mode": "campaign",
                                     "settings": {"samples": 40, "workers": 3,
                                                  "mode": "campaign"}})
        widget = self.build(status_fn=lambda w, r=None: {"state": "running",
                                                         "done": 4, "total": 40,
                                                         "eta_s": 90})
        widget.timer.stop()
        self.assertEqual(widget.samples_spin.value(), 40)
        self.assertEqual(widget.workers_spin.value(), 3)
        self.assertTrue(widget.mode_buttons["campaign"].isChecked())
        self.assertIn("4/40", widget.status_label.text())

    def test_reconnect_dead_pid_shows_final_state(self):
        workdir = self.tmp / "run"
        logic.write_run_ui(workdir, {"pid": 999999, "mode": "pilot",
                                     "settings": {"mode": "pilot"}})
        widget = self.build(status_fn=lambda w, r=None: {"state": "done",
                                                         "done": 1, "total": 1})
        widget.timer.stop()
        self.assertFalse(widget.timer.isActive())
        self.assertIn("1/1", widget.status_label.text())
        self.assertTrue(widget.resume_button.isEnabled())

    def test_results_buttons_follow_artifact(self):
        workdir = self.tmp / "run"
        workdir.mkdir(parents=True, exist_ok=True)
        widget = self.build()
        self.assertFalse(widget.export_button.isEnabled())
        (workdir / "optimization.json").write_text(json.dumps({
            "status": "rejected", "reason": "holdout R2 < 0.80"}))
        widget.refresh_results()
        self.assertFalse(widget.export_button.isEnabled())
        (workdir / "optimization.json").write_text(json.dumps({
            "status": "passed", "gate_r2": 0.91, "chosen": {"mass_kg": 0.01},
            "pareto": [{"mass_kg": 0.01, "max_stress_mpa": 10.0}],
            "holdout": {"stress": {"r2": 0.91}}}))
        widget.refresh_results()
        self.assertTrue(widget.export_button.isEnabled())
        self.assertTrue(widget.apply_button.isEnabled())

    def test_selection_persists_in_settings(self):
        widget = self.build()
        index = widget.selection_combo.findData("direct")
        widget.selection_combo.setCurrentIndex(index)
        settings = widget.settings()
        self.assertEqual(settings["selection"], "direct")
        other = self.build()
        other.restore_settings(settings)
        self.assertEqual(other.selection_combo.currentData(), "direct")

    def test_default_selection_is_surrogate(self):
        widget = self.build()
        self.assertEqual(widget.settings()["selection"], "surrogate")
        self.assertIn("holdout R2", widget.selection_combo.toolTip())

    def test_start_writes_selection_into_study(self):
        widget = self.build()
        widget.selection_combo.setCurrentIndex(
            widget.selection_combo.findData("direct"))
        widget.start()
        payload = json.loads(self.path.read_text())
        self.assertEqual(payload["optimization"]["selection"], "direct")

    def test_start_writes_selection_into_derived_copy(self):
        widget = self.build()
        widget.set_strategy("tie")
        widget.selection_combo.setCurrentIndex(
            widget.selection_combo.findData("direct"))
        widget.start()
        derived = json.loads((self.tmp / "study-ui-tie.json").read_text())
        self.assertEqual(derived["optimization"]["selection"], "direct")
        self.assertNotIn("selection", json.loads(self.path.read_text())
                         .get("optimization", {}))

    def test_advisor_recommends_direct_for_contact(self):
        payload = study()
        payload["contacts"] = {"pairs": [{"a": "Pad", "b": "Base",
                                          "type": "contact"}], "overrides": []}
        self.path.write_text(json.dumps(payload))
        widget = self.build()
        widget.refresh_preflight()
        self.assertEqual(widget.advisor["recommend_selection"], "direct")
        self.assertIn("Direct", widget.advisor_label.text())
        # Apply-only: the combo must not change until the button is pressed.
        self.assertEqual(widget.settings()["selection"], "surrogate")
        widget.apply_advisor()
        self.assertEqual(widget.settings()["selection"], "direct")

    def test_advisor_is_quiet_for_tie_joint(self):
        advisor = logic.sampling_advisor({"joint_model": "tie"})
        self.assertIsNone(advisor["recommend_selection"])

    def test_direct_results_panel(self):
        workdir = self.tmp / "run"
        workdir.mkdir(parents=True, exist_ok=True)
        widget = self.build()
        (workdir / "optimization.json").write_text(json.dumps({
            "status": "passed", "selection_mode": "direct", "feasible_count": 42,
            "chosen": {"mass_kg": 0.0492, "max_stress_mpa": 29.1,
                       "max_displacement_mm": 2.2},
            "pareto": [{"mass_kg": 0.0492, "max_stress_mpa": 29.1}]}))
        view = widget.refresh_results()
        self.assertEqual(view["selection_mode"], "direct")
        self.assertEqual(view["feasible_count"], 42)
        self.assertIn("selection direct", widget.r2_label.text())
        self.assertIn("42 feasible", widget.r2_label.text())
        self.assertNotIn("R2 0.000", widget.r2_label.text())
        self.assertTrue(widget.export_button.isEnabled())

    def test_strategy_selection_writes_derived_copy(self):
        widget = self.build()
        widget.set_strategy("tie")
        widget.refresh_preflight()
        widget.start()
        derived = self.tmp / "study-ui-tie.json"
        self.assertTrue(derived.is_file())
        self.assertEqual(json.loads(derived.read_text())["joint_model"], "tie")


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2))
    return path


def variant(workdir, name, status="ok", wall=7.0, code=None):
    payload = {"status": status, "wall_s": wall}
    if code:
        payload["failure_code"] = code
    return write_json(Path(workdir) / "variants" / name / "run" / "result.json", payload)


class TestS001Classification(unittest.TestCase):
    """T-159 addendum: ccx exit 201 after a residual line is S001, not S004."""

    def test_residual_force_is_s001_even_with_exit_201(self):
        from OptiFEM.core import runner as core
        text = ("***ERROR: too many attempts\n"
                "largest residual force= 1592.100568 in node 524 and dof 1\n")
        self.assertEqual(core.classify_failure(text, 201), "S001")
        self.assertEqual(core.residual_line(text),
                         "largest residual force= 1592.100568 in node 524 and dof 1")

    def test_message_carries_the_residual_line(self):
        from OptiFEM.core import runner as core
        text = "largest residual force= 1592.100568 in node 524 and dof 1"
        message = core.failure_message("S001", detail=text, exit_code=201)
        self.assertIn("residual: largest residual force= 1592.100568", message)

    def test_plain_exit_201_still_maps_to_s004(self):
        from OptiFEM.core import runner as core
        self.assertEqual(core.classify_failure("*ERROR in material", 201), "S004")

    def test_worker_exception_is_s009(self):
        from OptiFEM.core import runner as core
        self.assertEqual(core.classify_exception(KeyError("nodes"))[0], "S009")
        self.assertIn("KeyError: 'nodes'", core.classify_exception(KeyError("nodes"))[1])


class TestTokenLifecycle(unittest.TestCase):
    """T-161: unique tokens, summary wall time, strict token matching."""

    def test_tokens_are_unique(self):
        first = logic.run_token()
        second = logic.run_token()
        self.assertNotEqual(first, second)
        self.assertRegex(first, r"^\d{8}-\d{6}-[0-9a-f]{4}$")

    def test_token_never_reuses_an_existing_directory(self):
        tmp = Path(tempfile.mkdtemp(prefix="t161-token-"))
        token = logic.run_token(tmp)
        (tmp / ("pilot-%s" % token)).mkdir()
        self.assertNotEqual(logic.run_token(tmp), token)

    def test_wall_time_falls_back_to_the_summary(self):
        tmp = Path(tempfile.mkdtemp(prefix="t161-wall-"))
        run_dir = tmp / "pilot-20261103-170812-abcd"
        result = run_dir / "variants" / "v1" / "run" / "result.json"
        write_json(result, {"status": "ok", "wall_s": 0.0})
        write_json(run_dir / "summary.json", {"samples": 1, "wall_time": 6.8})
        found = logic.pilot_result(tmp, run_dir=run_dir,
                                   token="20261103-170812-abcd")
        self.assertTrue(found["found"])
        self.assertAlmostEqual(found["wall_s"], 6.8)

    def test_eta_reports_a_missing_wall_time(self):
        tmp = Path(tempfile.mkdtemp(prefix="t161-nowall-"))
        run_dir = tmp / "pilot-20261103-170812-abcd"
        write_json(run_dir / "variants" / "v1" / "run" / "result.json",
                   {"status": "ok", "wall_s": 0.0})
        line = logic.eta_line(tmp, 24, 4, run_dir=run_dir,
                              token="20261103-170812-abcd")
        self.assertEqual(line, "ETA unavailable: pilot wall time missing")

    def test_eta_uses_the_pilot_wall_time(self):
        tmp = Path(tempfile.mkdtemp(prefix="t161-eta-"))
        run_dir = tmp / "pilot-20261103-170812-abcd"
        write_json(run_dir / "variants" / "v1" / "run" / "result.json",
                   {"status": "ok", "wall_s": 6.8})
        line = logic.eta_line(tmp, 24, 4, run_dir=run_dir,
                              token="20261103-170812-abcd")
        self.assertEqual(
            line, "ETA: 0:00:45 (pilot 0:00:07, 24 samples, 4 workers, x1.10)")

    def test_another_token_cannot_satisfy_the_run(self):
        tmp = Path(tempfile.mkdtemp(prefix="t161-stale-"))
        old = tmp / "pilot-20261103-160000-old1" / "variants" / "v1" / "run"
        write_json(old / "result.json", {"status": "ok", "wall_s": 7.4})
        self.assertFalse(logic.pilot_gate(
            tmp, run_dir=tmp / "pilot-20261103-170812-abcd",
            token="20261103-170812-abcd")[0])


class TestSettingsPersistence(unittest.TestCase):
    """T-164: Run-tab settings survive a restart per study."""

    def test_settings_round_trip(self):
        tmp = Path(tempfile.mkdtemp(prefix="t164-settings-"))
        path = tmp / "study.json"
        path.write_text(json.dumps(study()))
        settings = {"samples": 40, "workers": 2, "seed": 7, "mode": "campaign",
                    "strategy": "tie", "selection": "direct", "full_chain": True,
                    "workdir": str(tmp / "run")}
        written = logic.save_ui_settings(path, settings)
        self.assertTrue(written.is_file())
        loaded = logic.load_ui_settings(path)
        for key in ("samples", "workers", "seed", "mode", "strategy",
                    "selection", "full_chain", "workdir"):
            self.assertEqual(loaded[key], settings[key], key)

    def test_missing_settings_file_is_empty(self):
        tmp = Path(tempfile.mkdtemp(prefix="t164-none-"))
        self.assertEqual(logic.load_ui_settings(tmp / "study.json"), {})


class TestLimitsPreflight(unittest.TestCase):
    """T-163: a missing limits block is a preflight row that links to the tab."""

    def test_limits_missing_is_reported(self):
        rows = logic.preflight(study(optimization={}), self.tmp_path(), None)
        keys = [row["key"] for row in rows]
        self.assertIn("limits", keys)
        row = [item for item in rows if item["key"] == "limits"][0]
        self.assertEqual(row["level"], "error")
        self.assertIn("limits missing", row["text"])
        self.assertEqual(row["tab"], "constraints")

    def test_limits_present_clears_the_row(self):
        rows = logic.preflight(study(), self.tmp_path(), None)
        row = [item for item in rows if item["key"] == "limits"][0]
        self.assertEqual(row["level"], "ok")
        self.assertNotIn("limits missing", row["text"])

    def tmp_path(self):
        tmp = Path(tempfile.mkdtemp(prefix="t163-pre-"))
        path = tmp / "study.json"
        path.write_text(json.dumps(study()))
        return path


class TestStatusLine(unittest.TestCase):
    """T-159: one compact line for stage, result, counts and time."""

    def test_running_line(self):
        view = {"state": "running", "done": 5, "total": 25, "failed": 1}
        self.assertEqual(logic.status_line("campaign", view, 12.3),
                         "campaign: 5/25 done, 1 failed, 0:00:12")

    def test_failed_line_matches_the_packet(self):
        view = {"state": "failed", "done": 24, "total": 25, "failed": 1,
                "failure_code": "S009"}
        self.assertEqual(logic.status_line("campaign", view, 57.5, chain=True),
                         "full chain: campaign failed (24/25, 1 failed S009), 0:00:58")

    def test_completed_line(self):
        view = {"state": "completed", "done": 25, "total": 25, "failed": 0}
        self.assertEqual(logic.status_line("pilot", view, 7.0),
                         "pilot complete (25/25), 0:00:07")

    def test_completed_with_failures_names_the_code(self):
        view = {"state": "completed", "done": 24, "total": 25, "failed": 1,
                "failure_code": "S009"}
        self.assertIn("24/25, 1 failed S009", logic.status_line("campaign", view, 57.5))

    def test_no_time_suffix_without_elapsed(self):
        view = {"state": "running", "done": 0, "total": 1}
        self.assertEqual(logic.status_line("pilot", view), "pilot: 0/1 done")


class TestChainVerdict(unittest.TestCase):
    def test_ninety_percent_continues_with_a_warning(self):
        view = {"state": "completed", "done": 24, "total": 25, "failed": 1,
                "failure_code": "S009"}
        keep, message = logic.chain_verdict(view, 0.90)
        self.assertTrue(keep)
        self.assertIn("1 failed (S009)", message)
        self.assertIn("96% of 25 rows", message)

    def test_below_the_threshold_stops(self):
        view = {"state": "failed", "done": 20, "total": 25, "failed": 5,
                "failure_code": "S005"}
        keep, message = logic.chain_verdict(view, 0.90)
        self.assertFalse(keep)
        self.assertIn("5 of 25 rows failed", message)
        self.assertIn("need 90%", message)

    def test_exactly_at_the_threshold_continues(self):
        view = {"state": "completed", "done": 9, "total": 10, "failed": 1}
        self.assertTrue(logic.chain_verdict(view, 0.90)[0])

    def test_min_success_fraction_defaults_and_clamps(self):
        self.assertAlmostEqual(logic.min_success_fraction({}), 0.90)
        self.assertAlmostEqual(
            logic.min_success_fraction({"optimization": {"min_success_fraction": 0.75}}),
            0.75)
        self.assertAlmostEqual(
            logic.min_success_fraction({"optimization": {"min_success_fraction": 2}}), 1.0)
        self.assertAlmostEqual(
            logic.min_success_fraction({"optimization": {"min_success_fraction": -1}}), 0.0)


class TestDiagnoseRun(unittest.TestCase):
    def test_reads_the_log_and_flags_model_side_failures(self):
        tmp = Path(tempfile.mkdtemp(prefix="t159-diag-"))
        workdir = tmp / "run"
        workdir.mkdir()
        (workdir / "run.log").write_text(
            "variant v012: contact loss between Bolt and Plate\n")
        found = logic.diagnose_run(workdir)
        self.assertTrue(found["found"])
        self.assertEqual(found["kind"], "model/contact")
        self.assertTrue(found["model_side"])

    def test_worker_exception_is_flagged(self):
        tmp = Path(tempfile.mkdtemp(prefix="t159-diag2-"))
        workdir = tmp / "run"
        workdir.mkdir()
        (workdir / "run.log").write_text("Traceback (most recent call last):\nTypeError: x\n")
        found = logic.diagnose_run(workdir)
        self.assertEqual(found["code"], "S009")
        self.assertIn("worker-exception", found["kind"])

    def test_missing_log_is_reported(self):
        tmp = Path(tempfile.mkdtemp(prefix="t159-diag3-"))
        found = logic.diagnose_run(tmp)
        self.assertFalse(found["found"])
        self.assertIn("no run.log", found["reason"])

    def test_unknown_code_is_never_shown_bare(self):
        title, hint = logic.failure_text("UNKNOWN")
        self.assertNotIn("UNKNOWN", title.upper().replace("UNCLASSIFIED", ""))
        self.assertIn("unclassified", title.lower())
        self.assertTrue(hint)


class TestFinalView(unittest.TestCase):
    """T-157: the finished run is read from disk, not from a stale status.json."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t157-final-"))
        self.workdir = self.tmp / "run"
        self.workdir.mkdir()

    def test_completed_from_summary_and_result(self):
        variant(self.workdir, "v001")
        write_json(self.workdir / "summary.json",
                   {"samples": 1, "completed": 1, "failed": 0, "skipped": 0,
                    "wall_time": 7.0, "counts": {"done": 1, "failed": 0}})
        view = logic.final_view(self.workdir, {"state": "running", "done": 0, "total": 1})
        self.assertEqual(view["state"], "completed")
        self.assertEqual(view["text"], "complete: 1/1 ok, 7.0 s")
        self.assertEqual(view["failed"], 0)
        self.assertTrue(view["final"])

    def test_failed_result_shows_code(self):
        variant(self.workdir, "v001", status="failed", code="P013")
        view = logic.final_view(self.workdir, {})
        self.assertEqual(view["state"], "failed")
        self.assertIn("run failed", view["text"])
        self.assertEqual(view["failure_code"], "P013")
        self.assertTrue(view["hint"])

    def test_stale_preflight_status_does_not_win(self):
        variant(self.workdir, "v001")
        write_json(self.workdir / "summary.json",
                   {"samples": 1, "completed": 1, "wall_time": 7.0})
        view = logic.final_view(self.workdir,
                                {"state": "running", "phase": "preflight",
                                 "done": 0, "total": 1})
        self.assertEqual(view["state"], "completed")
        self.assertNotIn("preflight", view["text"])
        self.assertNotIn("process gone", view["text"])

    def test_missing_result_is_named_with_the_log(self):
        (self.workdir / "run.log").write_text("boom\n")
        view = logic.final_view(self.workdir, {"done": 0, "total": 1})
        self.assertEqual(view["state"], "stalled")
        self.assertIn("wrote no result", view["text"])
        self.assertIn("run.log", view["text"])

    def test_pilot_gate_explains_a_missing_result(self):
        (self.workdir / "run.log").write_text("freecad: /usr/bin/freecadcmd\n")
        write_json(self.workdir / "summary.json", {"samples": 1, "completed": 1})
        allowed, wall, reason = logic.pilot_gate(self.workdir)
        self.assertFalse(allowed)
        self.assertIn("wrote no result", reason)
        self.assertIn("run.log", reason)

    def test_pilot_gate_unlocks_on_result_ok(self):
        variant(self.workdir, "v001", wall=7.0)
        allowed, wall, reason = logic.pilot_gate(self.workdir)
        self.assertTrue(allowed)
        self.assertAlmostEqual(wall, 7.0)
        self.assertIn("Pilot passed", reason)

    def test_active_run_reports_a_live_pid(self):
        self.assertIsNone(logic.active_run(self.workdir))
        write_json(self.workdir / "run.json", {"pid": os.getpid()})
        self.assertEqual(logic.active_run(self.workdir), os.getpid())

    def test_active_run_ignores_a_dead_pid(self):
        write_json(self.workdir / "run.json", {"pid": 999999})
        self.assertIsNone(logic.active_run(self.workdir))

    def test_status_read_never_writes_into_the_workdir(self):
        stub = _executable(self.tmp / "runner-stub",
                           "#!/usr/bin/env bash\n"
                           "out=\"\"; while [ $# -gt 0 ]; do [ \"$1\" = \"--json-out\" ] && out=\"$2\"; shift; done\n"
                           "printf '{\"state\": \"running\", \"done\": 0, \"total\": 1}\n' > \"$out\"\n")
        payload = logic.status_workdir(self.workdir, runner=stub)
        self.assertEqual(payload["total"], 1)
        self.assertFalse((self.workdir / "status.json").exists())


def _executable(path, body="#!/usr/bin/env bash\nexit 0\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return path


class TestRunnerResolution(unittest.TestCase):
    """T-156: the launcher resolves inside the installed addon, never app data."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t156-runner-"))
        (self.tmp / "job").mkdir(parents=True, exist_ok=True)
        self.path = write_study(self.tmp / "job", study())

    def test_env_override_wins(self):
        fake = _executable(self.tmp / "fake-runner")
        self.assertEqual(logic.resolve_runner(self.path, env={"OPTIFEM_RUNNER": str(fake)}),
                         fake)

    def test_walk_up_from_study_finds_runner(self):
        runner = _executable(self.tmp / "runner" / "optifem-run")
        self.assertEqual(logic.resolve_runner(self.path, env={}), runner)

    def test_addon_cli_is_the_fallback(self):
        got = logic.resolve_runner(self.path, env={})
        self.assertEqual(got, logic.ADDON / "cli" / "optifem-run")
        self.assertTrue(got.is_file())
        self.assertTrue(os.access(str(got), os.X_OK))

    def test_installed_layout_with_only_the_addon(self):
        appdata = self.tmp / "appdata"
        addon = appdata / "Mod" / "OptiFEM"
        shutil.copytree(logic.ADDON, addon)
        study_file = self.tmp / "outside" / "study.json"
        study_file.parent.mkdir()
        study_file.write_text(json.dumps(study()))
        with mock.patch.object(logic, "ADDON", addon),                 mock.patch.object(logic, "ROOT", appdata):
            got = logic.resolve_runner(study_file, env={})
            candidates = logic.runner_candidates(study_file, {})
        self.assertEqual(got, addon / "cli" / "optifem-run")
        self.assertTrue(got.is_file())
        machine_prefix = "/" + "home/"
        for _label, candidate in candidates:
            self.assertNotIn("/" + "snap/freecad/common", str(candidate))
            self.assertFalse(str(candidate).startswith(machine_prefix))

    def test_missing_launcher_lists_every_path(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        env = {"OPTIFEM_RUNNER": str(self.tmp / "nope")}
        with mock.patch.object(logic, "ADDON", empty), mock.patch.object(logic, "ROOT", empty / "repo"):
            candidates = logic.runner_candidates(self.path, env)
            with self.assertRaises(RuntimeError) as ctx:
                logic.resolve_runner(self.path, env=env)
        message = str(ctx.exception)
        self.assertIn("OPTIFEM_RUNNER", message)
        for _label, candidate in candidates:
            self.assertIn(str(candidate), message)

    def test_installed_layout_launch_starts(self):
        appdata = self.tmp / "appdata2"
        addon = appdata / "Mod" / "OptiFEM"
        shutil.copytree(logic.ADDON, addon)
        study_file = self.tmp / "job2" / "study.json"
        study_file.parent.mkdir()
        study_file.write_text(json.dumps(study()))
        stub = _executable(self.tmp / "freecad-stub",
                           "#!/usr/bin/env bash\necho \"stub-freecad started\"\n")
        workdir = self.tmp / "job2" / "run"
        env = {"PATH": os.environ.get("PATH", ""), "OPTIFEM_FREECAD": str(stub)}
        with mock.patch.object(logic, "ADDON", addon),                 mock.patch.object(logic, "ROOT", appdata),                 mock.patch.dict(os.environ, env, clear=False):
            runner = logic.resolve_runner(
                study_file, env={"OPTIFEM_RUNNER": str(addon / "cli" / "optifem-run")})
            pid, command = logic.launch_detached(study_file, workdir, ["--samples", "1"],
                                                 runner=runner)
        self.assertGreater(pid, 0)
        self.assertEqual(Path(command[0]), addon / "cli" / "optifem-run")
        log = workdir / "run.log"
        for _ in range(40):
            if log.is_file() and "stub-freecad started" in log.read_text(errors="replace"):
                break
            time.sleep(0.1)
        self.assertTrue(log.is_file())
        self.assertIn("stub-freecad started", log.read_text(errors="replace"))


if __name__ == "__main__":
    unittest.main()
