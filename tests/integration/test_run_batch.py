"""T-158: Run tab state machine - completion, Run full, fresh runs, DOE, actions."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.gui import run_tab as logic

MATERIALS = ("# optifem-units: stress=MPa density=kg/m3\n"
             "name,E,nu,density,yield\nSteel,210000,0.3,7850,250\n")


def study():
    return {
        "name": "batch-study", "schema": "optifem/study/v1",
        "base_document": "model.FCStd",
        "parameters": [{"id": "Length", "type": "continuous", "min": 10.0,
                        "max": 20.0, "active": True,
                        "binding": {"kind": "property", "object": "Pad",
                                    "property": "Length"}}],
        "parts": [{"name": "Pad", "material": "Steel", "volume_mm3": 1000.0}],
        "materials_file": "materials.csv",
        "loads": [{"id": "FIX1", "name": "base", "type": "fixed",
                   "target": {"kind": "box", "part": "Pad",
                              "box": {"x": [-1, 1], "y": [-1, 1], "z": [-0.5, 0.5]}},
                   "dof": ["ux", "uy", "uz"], "value": 0.0},
                  # G-064 (T-214): force = magnitude x unit(direction); [0,0,-1] gives -Z.
                  {"id": "LC1", "name": "push", "type": "force", "magnitude": 100.0,
                   "direction": [0, 0, -1], "dof": 3, "total": True,
                   "target": {"kind": "box", "part": "Pad",
                              "box": {"x": 500, "y": 500, "z": [9.5, 10.5]}}}],
        "contacts": {"pairs": [], "overrides": []},
        "optimization": {"limits": {"max_displacement_mm": 5.0,
                                    "max_stress_mpa": 30.0}},
        "mesh": {"size": 2, "order": 1}, "solver": {"timeout_s": 600},
    }


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2))
    return path


def finish(workdir, status="ok", wall=7.0):
    result = {"status": status, "wall_s": wall}
    if status != "ok":
        result["failure_code"] = "P013"
    write_json(Path(workdir) / "variants" / "v001" / "run" / "result.json", result)
    write_json(Path(workdir) / "summary.json",
               {"samples": 1, "completed": 1 if status == "ok" else 0,
                "failed": 0 if status == "ok" else 1, "wall_time": wall,
                "counts": {"done": 1 if status == "ok" else 0,
                           "failed": 0 if status == "ok" else 1}})
    (Path(workdir) / "run.log").write_text("completed=1 failed=0, %.1f s\n" % wall)


def stage_artifact(workdir, args):
    """T-225: 'complete' needs each stage's own artefact, so a fake stage
    writes it too (optimization.json, export manifest, report)."""
    workdir = Path(workdir)
    if "--optimize" in args:
        write_json(workdir / "optimization.json", {"status": "passed"})
    elif "--export" in args:
        write_json(workdir / "export" / "export_manifest.json", {})
    elif "--report" in args:
        (workdir / "export" / "report").mkdir(parents=True, exist_ok=True)
        (workdir / "export" / "report" / "report.html").write_text("<html/>")


class Base(unittest.TestCase):
    def setUp(self):
        from OptiFEM.gui import run_widget
        self.tmp = Path(tempfile.mkdtemp(prefix="t158-run-"))
        (self.tmp / "materials.csv").write_text(MATERIALS)
        self.path = self.tmp / "study.json"
        self.path.write_text(json.dumps(study(), indent=2))
        self.workdir = self.tmp / "run"
        self.workdir.mkdir()
        self.launches = []
        self.opened = []

        self.launch_dirs = []

        def launcher(study_path, workdir, args, runner=None):
            self.launches.append(list(args))
            self.launch_dirs.append(str(workdir))
            return 999999, ["stub"]

        self.widget = run_widget.Run.create(
            None, self.path, self.workdir,
            status_fn=lambda *a, **k: {"state": "running", "phase": "preflight",
                                       "done": 0, "total": 1},
            launcher=launcher,
            opener=lambda path: self.opened.append(str(path)) or True)
        self.widget.watch_timer.stop()

    def tearDown(self):
        try:
            self.widget.timer.stop()
            self.widget.watch_timer.stop()
        except Exception:
            pass


class TestCompletionSticks(Base):
    def test_completion_survives_refresh(self):
        finish(self.workdir)
        self.widget.poll()
        self.assertTrue(self.widget.completed)
        self.assertEqual(self.widget.progress.value(), 100)
        text = self.widget.status_label.text()
        self.widget.refresh_from_disk(force=True)
        self.widget.poll()
        self.assertEqual(self.widget.progress.value(), 100)
        self.assertEqual(self.widget.status_label.text(), text)

    def test_start_clears_the_completed_state(self):
        finish(self.workdir)
        self.widget.poll()
        self.assertEqual(self.widget.progress.value(), 100)
        self.widget.start()
        self.assertEqual(len(self.launches), 1)
        self.assertFalse(self.widget.completed)
        self.assertEqual(self.widget.progress.value(), 0)
        self.assertIn("starting", self.widget.status_label.text())
        # The previous summary moved aside, so the old result cannot win.
        self.assertFalse((self.workdir / "summary.json").exists())

    def test_old_pilot_does_not_satisfy_a_new_run(self):
        finish(self.workdir, wall=7.0)
        self.widget.poll()
        self.assertTrue(self.widget.completed)
        self.widget.start()
        view = self.widget.poll()
        self.assertNotEqual(view["state"], "completed")
        self.assertFalse(self.widget.completed)


class TestRunFull(Base):
    def test_run_full_disables_the_mode_buttons(self):
        self.widget.chain_check.setChecked(True)
        for mode in ("pilot", "campaign", "optimize", "export", "report"):
            self.assertFalse(self.widget.mode_buttons[mode].isEnabled(), mode)
            self.assertIn("Full chain", self.widget.mode_buttons[mode].toolTip())
        self.assertEqual(self.widget.settings()["mode"], "full")
        self.assertGreaterEqual(self.widget.samples_spin.value(), 24)
        # T-234: no separate mode note; the checkbox tooltip names the chain.
        self.assertIn("pilot", self.widget.chain_check.toolTip())
        self.assertIn("report", self.widget.chain_check.toolTip())

    def test_unchecking_restores_the_modes(self):
        self.widget.chain_check.setChecked(True)
        self.widget.chain_check.setChecked(False)
        # T-164: the gate decides Campaign/Optimize; no pilot yet -> locked.
        for mode in ("pilot", "export", "report"):
            self.assertTrue(self.widget.mode_buttons[mode].isEnabled(), mode)
        for mode in ("campaign", "optimize"):
            self.assertFalse(self.widget.mode_buttons[mode].isEnabled(), mode)
        self.assertTrue(self.widget.mode_buttons["pilot"].isChecked())
        self.assertEqual(self.widget.settings()["mode"], "pilot")

    def test_chain_runs_every_stage(self):
        def launcher(study_path, workdir, args, runner=None):
            self.launches.append(list(args))
            finish(workdir, wall=1.0)
            stage_artifact(workdir, args)
            return 999999, ["stub"]

        self.widget.launcher = launcher
        self.widget.chain_check.setChecked(True)
        self.widget.start()
        for _ in range(12):
            self.widget.poll()
            if self.widget.chain is None and "chain complete" in self.widget.stage_label.text():
                break
        self.assertEqual(len(self.launches), 4)
        self.assertIn("chain complete", self.widget.stage_label.text())
        self.assertIn("pilot ok", self.widget.stage_label.text())
        self.assertIn("report ok", self.widget.stage_label.text())

    def test_chain_stops_on_a_failed_stage(self):
        calls = {"n": 0}

        def launcher(study_path, workdir, args, runner=None):
            calls["n"] += 1
            finish(workdir, status="ok" if calls["n"] == 1 else "failed", wall=1.0)
            return 999999, ["stub"]

        self.widget.launcher = launcher
        self.widget.chain_check.setChecked(True)
        self.widget.start()
        for _ in range(6):
            self.widget.poll()
        self.assertEqual(calls["n"], 2)
        self.assertIn("chain stopped at optimize", self.widget.stage_label.text())
        self.assertNotEqual(self.widget.failure_label.text(), "None")


class TestFreshState(Base):
    """T-159: Start never shows a previous run's summary, counts or bar."""

    def test_start_clears_stale_counts_and_results(self):
        finish(self.workdir, wall=7.0)
        write_json(self.workdir / "study.db", {})  # not a DB: must be archived
        self.widget.poll()
        self.assertTrue(self.widget.completed)
        self.widget.start()
        self.assertFalse((self.workdir / "summary.json").exists())
        self.assertFalse((self.workdir / "study.db").exists())
        self.assertEqual(self.widget.progress.value(), 0)
        self.assertIn("starting", self.widget.status_label.text())
        self.assertNotIn("complete", self.widget.status_label.text())
        self.assertNotIn("24/25", self.widget.status_label.text())

    def test_launch_failure_shows_start_failed_at_zero(self):
        finish(self.workdir, wall=7.0)
        self.widget.poll()

        def boom(*args, **kwargs):
            raise RuntimeError("launcher not found")

        self.widget.launcher = boom
        self.widget.start()
        self.assertEqual(self.widget.progress.value(), 0)
        self.assertIn("start failed", self.widget.status_label.text())
        self.assertIn("launcher not found", self.widget.status_label.text())
        self.assertFalse(self.widget.completed)
        self.assertNotIn("complete", self.widget.status_label.text())


class TestPilotIsolation(Base):
    """T-159 addendum: a pilot must never reuse a campaign workdir."""

    def test_pilot_uses_a_token_directory_with_campaign_rows_present(self):
        write_json(self.workdir / "summary.json",
                   {"samples": 25, "completed": 24, "failed": 1,
                    "wall_time": 57.5, "counts": {"done": 24, "failed": 1}})
        self.widget.start()
        self.assertEqual(len(self.launches), 1)
        launched = Path(self.launch_dirs[0])
        self.assertEqual(launched.parent, self.workdir)
        self.assertTrue(launched.name.startswith("pilot-"), launched)
        self.widget.poll()
        text = self.widget.status_label.text()
        self.assertNotIn("24/25", text)
        self.assertIn("pilot", text)

    def test_campaign_keeps_the_base_workdir(self):
        self.widget.mode_buttons["campaign"].setChecked(True)
        finish(self.workdir, wall=7.0)  # a passing pilot is required
        self.widget.start()
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(Path(self.launch_dirs[0]), self.workdir)


class TestPilotLookup(Base):
    """T-159 addendum 2: gate/ETA follow the current run's pilot directory."""

    def token_dir(self, token="20261103-162105"):
        path = self.workdir / ("pilot-%s" % token) / "variants" / "v001" / "run"
        write_json(path / "result.json", {"status": "ok", "wall_s": 7.0})
        return path

    def test_gate_and_eta_use_the_token_pilot(self):
        self.token_dir()
        allowed, wall, reason = logic.pilot_gate(
            self.workdir, run_dir=self.workdir, token="20261103-162105")
        self.assertTrue(allowed, reason)
        self.assertAlmostEqual(wall, 7.0)
        line = logic.eta_line(self.workdir, 24, 4,
                              run_dir=self.workdir, token="20261103-162105")
        self.assertEqual(
            line, "ETA: 0:00:46 (pilot 0:00:07, 24 samples, 4 workers, x1.10)")

    def test_gate_unlocks_in_the_session_after_a_pilot(self):
        def launcher(study_path, workdir, args, runner=None):
            self.launches.append(list(args))
            self.launch_dirs.append(str(workdir))
            finish(workdir, wall=7.0)
            return 999999, ["stub"]

        self.widget.launcher = launcher
        self.widget.start()
        self.widget.poll()
        allowed, wall, reason = logic.pilot_gate(
            self.workdir, run_dir=self.widget.run_dir, token=self.widget.run_token)
        self.assertTrue(allowed, reason)
        self.assertAlmostEqual(wall, 7.0)
        self.assertIn("pilot 0:00:07", self.widget.eta_label.toolTip())

    def test_gate_and_eta_survive_attach(self):
        from OptiFEM.gui import run_widget

        def launcher(study_path, workdir, args, runner=None):
            self.launch_dirs.append(str(workdir))
            finish(workdir, wall=7.0)
            return 999999, ["stub"]

        self.widget.launcher = launcher
        self.widget.start()
        self.widget.poll()
        fresh = run_widget.Run.create(None, self.path, self.workdir,
                                         status_fn=lambda *a, **k: None)
        fresh.watch_timer.stop()
        self.assertTrue(logic.pilot_gate(
            self.workdir, run_dir=fresh.run_dir, token=fresh.run_token)[0],
            fresh.run_dir)
        self.assertIn("ETA:", fresh.eta_label.toolTip())
        self.assertIn("pilot 0:00:07", fresh.eta_label.toolTip())

    def test_campaign_rows_elsewhere_do_not_unlock(self):
        other = self.tmp / "other-run"
        finish(other, wall=57.5)
        allowed, wall, reason = logic.pilot_gate(self.workdir)
        self.assertFalse(allowed)
        self.assertIsNone(wall)
        self.assertIn("pilot result not found in", reason)

    def test_token_nested_result_is_found(self):
        token = "20261103-165305"
        nested = (self.workdir / ("pilot-%s" % token) / "variants" / "be98f7e4562873d3"
                  / "run")
        write_json(nested / "result.json", {"status": "ok", "wall_s": 7.4})
        write_json(self.workdir / "run.json",
                   {"run_token": token, "run_dir": str(self.workdir / ("pilot-%s" % token))})
        allowed, wall, reason = logic.pilot_gate(self.workdir, token=token)
        self.assertTrue(allowed, reason)
        self.assertAlmostEqual(wall, 7.4)
        self.assertEqual(
            logic.eta_line(self.workdir, 24, 4, token=token),
            "ETA: 0:00:49 (pilot 0:00:07, 24 samples, 4 workers, x1.10)")

    def test_campaign_rows_are_not_mistaken_for_the_pilot(self):
        token = "20261103-170000"
        pilot = self.workdir / ("pilot-%s" % token) / "variants" / "p1" / "run"
        write_json(pilot / "result.json", {"status": "ok", "wall_s": 7.4})
        for index in range(3):
            write_json(self.workdir / "variants" / ("v%d" % index) / "run" / "result.json",
                       {"status": "ok", "wall_s": 57.5})
        write_json(self.workdir / "run.json", {"run_token": token})
        allowed, wall, reason = logic.pilot_gate(self.workdir, token=token)
        self.assertTrue(allowed, reason)
        self.assertAlmostEqual(wall, 7.4)

    def test_nested_campaign_path_is_searched(self):
        nested = self.workdir / "campaign" / "variants" / "c1" / "run"
        write_json(nested / "result.json", {"status": "ok", "wall_s": 9.0})
        allowed, wall, reason = logic.pilot_gate(self.workdir)
        self.assertTrue(allowed, reason)
        self.assertAlmostEqual(wall, 9.0)

    def test_deeply_nested_result_is_found_by_the_bounded_walk(self):
        deep = self.workdir / "results" / "run"
        write_json(deep / "result.json", {"status": "ok", "wall_s": 6.0})
        allowed, wall, reason = logic.pilot_gate(self.workdir)
        self.assertTrue(allowed, reason)
        self.assertAlmostEqual(wall, 6.0)

    def test_missing_result_lists_every_searched_path(self):
        allowed, _wall, reason = logic.pilot_gate(self.workdir)
        self.assertFalse(allowed)
        self.assertIn("pilot result not found in", reason)
        self.assertIn("variants/*/run/result.json", reason)
        self.assertIn("**/result.json", reason)

    def test_locked_message_shows_the_lookup_path(self):
        allowed, _wall, reason = logic.pilot_gate(
            self.workdir, run_dir=self.workdir, token="20261103-162105")
        self.assertFalse(allowed)
        self.assertIn(str(self.workdir), reason)
        self.assertIn("pilot*/variants/*/run/result.json", reason)


class TestConsecutivePilots(Base):
    """T-161: every Start gets a unique token, and only that token counts."""

    def test_two_starts_use_distinct_pilot_directories(self):
        self.widget.start()
        first = self.widget.run_dir
        first_token = self.widget.run_token
        self.widget.state = "finished"
        self.widget.pid = None
        self.widget.start()
        second = self.widget.run_dir
        self.assertNotEqual(first, second)
        self.assertNotEqual(first_token, self.widget.run_token)
        self.assertTrue(first.name.startswith("pilot-"))
        self.assertTrue(second.name.startswith("pilot-"))

    def test_running_pilot_does_not_search_or_report_missing_results(self):
        self.widget.launcher = lambda *a, **k: (os.getpid(), ["stub"])
        self.widget.start()
        self.widget.state = "running"
        self.widget.refresh_preflight()
        self.assertIn("pilot running (pid %s)" % os.getpid(),
                      self.widget.pilot_banner.text())
        self.assertNotIn("not found", self.widget.pilot_banner.text())
        self.assertIn("pilot running", self.widget.eta_label.toolTip())
        self.assertFalse(self.widget.mode_buttons["campaign"].isEnabled())

    def test_stale_token_result_cannot_unlock_the_new_run(self):
        old = self.workdir / "pilot-20261103-160000-old1" / "variants" / "v1" / "run"
        write_json(old / "result.json", {"status": "ok", "wall_s": 7.4})
        self.widget.start()  # new token, launcher writes nothing
        allowed = self.widget._apply_pilot_gate()
        self.assertFalse(allowed)
        self.assertNotIn("Pilot passed", self.widget.pilot_banner.text())
        self.assertIn("pilot result not found", self.widget.pilot_banner.text())

    def test_wall_time_comes_from_the_summary(self):
        self.widget.start()
        self.widget.state = "finished"
        self.widget.pid = None
        token = self.widget.run_token
        self.assertTrue(token)
        run_dir = self.widget.run_dir
        write_json(run_dir / "variants" / "v1" / "run" / "result.json",
                   {"status": "ok", "wall_s": 0.0})
        write_json(run_dir / "summary.json", {"samples": 1, "wall_time": 6.8})
        allowed, wall, reason = logic.pilot_gate(
            self.workdir, run_dir=run_dir, token=token)
        self.assertTrue(allowed, reason)
        self.assertAlmostEqual(wall, 6.8)
        self.widget._apply_pilot_gate()
        self.assertIn("pilot 0:00:07", self.widget.eta_label.toolTip())


class TestSettingsAndGateRefresh(Base):
    """T-164: settings survive a restart; a pilot unlocks the gate itself."""

    def test_settings_are_restored_on_restart(self):
        from OptiFEM.gui import run_widget

        self.widget.samples_spin.setValue(40)
        self.widget.workers_spin.setValue(2)
        self.widget.seed_spin.setValue(7)
        self.widget.mode_buttons["campaign"].setChecked(True)
        self.widget.set_strategy("tie")
        self.widget.selection_combo.setCurrentIndex(
            self.widget.selection_combo.findData("direct"))
        self.widget.chain_check.setChecked(True)
        self.widget.save_settings()
        fresh = run_widget.Run.create(None, self.path, self.workdir,
                                         status_fn=lambda *a, **k: None)
        fresh.watch_timer.stop()
        self.assertEqual(fresh.samples_spin.value(), 40)
        self.assertEqual(fresh.workers_spin.value(), 2)
        self.assertEqual(fresh.seed_spin.value(), 7)
        self.assertTrue(fresh.chain_check.isChecked())
        self.assertEqual(fresh.selection_combo.currentData(), "direct")
        self.assertEqual(fresh.settings()["strategy"], "tie")

    def test_pilot_completion_enables_the_gate_without_a_toggle(self):
        def launcher(study_path, workdir, args, runner=None):
            finish(workdir, wall=6.8)
            return 999999, ["stub"]

        self.widget.launcher = launcher
        self.widget.start()
        self.widget.poll()
        # No Run full interaction: the completion callback refreshed the gate.
        self.assertTrue(self.widget.mode_buttons["campaign"].isEnabled())
        self.assertTrue(self.widget.mode_buttons["optimize"].isEnabled())
        self.assertIn("pilot 0:00:07", self.widget.eta_label.toolTip())
        self.assertIn("Pilot passed", self.widget.pilot_banner.text())

    def test_refresh_gate_state_is_the_entry_point(self):
        self.assertFalse(self.widget.refresh_gate_state())
        finish(self.workdir, wall=6.8)
        self.widget.pilot_cache = None
        self.assertTrue(self.widget.refresh_gate_state())
        self.assertTrue(self.widget.mode_buttons["campaign"].isEnabled())


class TestChainTolerance(Base):
    """T-162: the chain is pilot -> optimize -> export -> report."""

    def _stage_launcher(self, done=24, failed=1):
        def launcher(study_path, workdir, args, runner=None):
            self.launches.append(list(args))
            stage = self.widget.chain_stage
            if stage == "pilot":
                finish(workdir, wall=7.0)
            elif stage == "optimize":
                finish(workdir, wall=7.0)
                write_json(Path(workdir) / "summary.json",
                           {"samples": 25, "completed": done, "failed": failed,
                            "wall_time": 57.5,
                            "counts": {"done": done, "failed": failed}})
            else:
                finish(workdir, wall=1.0)
            stage_artifact(workdir, args)
            return 999999, ["stub"]
        return launcher

    def test_ninety_percent_continues(self):
        self.widget.launcher = self._stage_launcher(24, 1)
        self.widget.chain_check.setChecked(True)
        self.widget.start()
        for _ in range(16):
            self.widget.poll()
            if self.widget.chain is None:
                break
        stages = [item[0] for item in self.widget.chain_results]
        self.assertEqual(stages, ["pilot", "optimize", "export", "report"])
        verdicts = {name: verdict for name, _state, _code, verdict
                    in self.widget.chain_results}
        self.assertIn("1 failed", verdicts.get("optimize", ""))

    def test_below_the_threshold_stops(self):
        self.widget.launcher = self._stage_launcher(20, 5)
        self.widget.chain_check.setChecked(True)
        self.widget.start()
        for _ in range(12):
            self.widget.poll()
            if self.widget.chain is None:
                break
        stages = [item[0] for item in self.widget.chain_results]
        self.assertEqual(stages, ["pilot", "optimize"])
        self.assertIn("chain stopped at optimize", self.widget.stage_label.text())


class TestEtaAndDoe(Base):
    def test_eta_starts_empty_then_uses_the_pilot(self):
        # T-234: unknown ETA is hidden; the reason is in the tooltip.
        self.assertEqual(self.widget.eta_label.text(), "")
        self.assertFalse(self.widget.eta_label.isVisibleTo(self.widget.widget))
        self.assertIn("needs a passing pilot", self.widget.eta_label.toolTip())
        finish(self.workdir, wall=7.0)
        self.widget.poll()
        text = self.widget.eta_label.toolTip()
        self.assertTrue(self.widget.eta_label.text().startswith("ETA "))
        self.assertIn("ETA:", text)
        self.assertIn("pilot 0:00:07", text)
        self.assertIn("x1.10", text)

    def test_doe_progress_from_payload_and_manifest(self):
        payload = {"state": "running", "done": 5, "total": 24, "running": 3}
        write_json(self.workdir / "campaign" / "manifest.json", {"workers": 4})
        view = logic.doe_progress(payload, self.workdir)
        self.assertEqual((view["done"], view["total"], view["running"], view["workers"]),
                         (5, 24, 3, 4))
        self.assertEqual(view["text"], "DOE: 5/24 (running 3, workers 4)")

    def test_doe_never_reports_zero_over_zero_with_rows(self):
        payload = {"state": "running", "done": 0, "total": 0, "running": 1}
        view = logic.doe_progress(payload, self.workdir)
        self.assertNotEqual(view["text"], "DOE: 0/0 (running 1, workers 0)")
        self.assertTrue(view["total"] >= view["running"])

    def test_widget_shows_doe_line(self):
        self.widget.status_fn = lambda *a, **k: {"state": "running", "done": 2,
                                                 "total": 8, "running": 1}
        write_json(self.workdir / "campaign" / "manifest.json", {"workers": 2})
        self.widget.poll()
        self.assertEqual(self.widget.doe_label.text(), "DOE: 2/8 (running 1, workers 2)")


class TestOpenButtons(Base):
    def test_open_log_uses_the_opener(self):
        finish(self.workdir)
        self.assertTrue(self.widget.open_log())
        self.assertEqual(self.opened[-1], str(self.workdir / "run.log"))

    def test_open_workdir_creates_and_opens(self):
        target = self.tmp / "made" / "run"
        self.widget.workdir = target
        self.assertTrue(self.widget.open_workdir())
        self.assertTrue(target.is_dir())
        self.assertEqual(self.opened[-1], str(target))

    def test_buttons_disabled_without_a_run(self):
        self.widget.workdir = None
        self.widget._update_open_buttons()
        self.assertFalse(self.widget.open_workdir_button.isEnabled())
        self.assertFalse(self.widget.open_log_button.isEnabled())
        self.assertIn("Start a run", self.widget.open_log_button.toolTip())


class TestActions(Base):
    def test_export_creates_files_and_re_enables(self):
        created = []

        def command_runner(study_path, workdir, args, runner=None):
            (Path(workdir) / "export").mkdir(parents=True, exist_ok=True)
            (Path(workdir) / "export" / "results.csv").write_text("a,b\n")
            created.append(list(args))
            return True, "exported", "", ["stub"]

        self.widget.command_runner = command_runner
        self.widget.results_view = {"can_export": True}
        self.assertTrue(self.widget.export_now())
        self.assertEqual(created, [["--export"]])
        self.assertTrue((self.workdir / "export" / "results.csv").is_file())
        self.assertIn("Export done", self.widget.status_label.text())
        self.assertTrue(self.widget.export_button.isEnabled())

    def test_report_opens_the_html(self):
        report_dir = self.workdir / "export" / "report"
        report_dir.mkdir(parents=True)
        html = report_dir / "report.html"
        html.write_text("<html/>")

        class FakeTask:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.running = False

            def start(self):
                return self

            def snapshot(self):
                return {"state": "done", "stage": "done",
                        "message": "html, 0 figure(s)", "error": None,
                        "events": [], "result": {
                            "path": str(html), "backend": "html",
                            "figure_count": 0, "figures": [],
                            "warnings": [], "latex_reason": None}}

        self.widget.report_task_factory = FakeTask
        self.widget.results_view = {"can_export": True}
        self.assertTrue(self.widget.report_now())
        self.widget._poll_report()
        self.assertIn("report.html", self.opened[-1])

    def test_failure_shows_stderr_and_re_enables(self):
        def command_runner(study_path, workdir, args, runner=None):
            return False, "", "boom: no solver", ["stub"]

        self.widget.command_runner = command_runner
        self.widget.results_view = {"can_export": True}
        self.assertFalse(self.widget.export_now())
        self.assertIn("boom: no solver", self.widget.failure_label.text())
        self.assertIn("boom: no solver", self.widget.failure_log.toPlainText())
        self.assertEqual(self.widget.busy, None)


if __name__ == "__main__":
    unittest.main()
