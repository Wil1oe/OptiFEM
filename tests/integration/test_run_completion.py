"""T-157: a finished run must show its real result, and never relaunch itself."""

import json
import os
import sys
import tempfile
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
        "name": "completion-study", "schema": "optifem/study/v1",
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


def write_study(tmp):
    base = Path(tmp)
    (base / "materials.csv").write_text(MATERIALS)
    path = base / "study.json"
    path.write_text(json.dumps(study(), indent=2))
    return path


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2))
    return path


def stale_status():
    # What the tab used to show forever: a preflight snapshot from a dead run.
    return {"state": "running", "phase": "preflight", "done": 0, "total": 1}


class TestFinishedRun(unittest.TestCase):
    def setUp(self):
        from OptiFEM.gui import run_widget
        self.tmp = Path(tempfile.mkdtemp(prefix="t157-run-"))
        self.path = write_study(self.tmp)
        self.workdir = self.tmp / "run"
        self.workdir.mkdir()
        self.launches = []

        def launcher(study_path, workdir, args, runner=None):
            self.launches.append(list(args))
            return 999999, ["stub"]

        def status_fn(workdir, runner=None):
            return stale_status()

        self.widget = run_widget.Run.create(
            None, self.path, self.workdir, status_fn=status_fn, launcher=launcher)
        self.widget.watch_timer.stop()

    def finish(self, status="ok", wall=7.0, code=None, summary=True):
        result = {"status": status, "wall_s": wall}
        if code:
            result["failure_code"] = code
        write_json(self.workdir / "variants" / "v001" / "run" / "result.json", result)
        if summary:
            write_json(self.workdir / "summary.json",
                       {"samples": 1, "completed": 1 if status == "ok" else 0,
                        "failed": 0 if status == "ok" else 1, "wall_time": wall,
                        "counts": {"done": 1 if status == "ok" else 0,
                                   "failed": 0 if status == "ok" else 1}})
        (self.workdir / "run.log").write_text("freecad: /usr/bin/freecadcmd\n")

    def test_pilot_completion_replaces_the_stuck_label(self):
        self.finish()
        view = self.widget.poll()
        self.assertEqual(view["state"], "completed")
        self.assertIn("pilot complete (1/1), 0:00:07", self.widget.status_label.text())
        self.assertNotIn("preflight", self.widget.status_label.text())
        self.assertNotIn("process gone", self.widget.status_label.text())
        self.assertEqual(self.widget.state, "finished")
        self.assertEqual(self.widget.progress.value(), 100)

    def test_pilot_gate_unlocks_after_completion(self):
        self.finish()
        self.widget.poll()
        allowed, wall, reason = logic.pilot_gate(self.workdir)
        self.assertTrue(allowed, reason)
        self.assertAlmostEqual(wall, 7.0)

    def test_failure_is_shown_with_hint(self):
        self.finish(status="failed", wall=0.4, code="P013")
        view = self.widget.poll()
        self.assertEqual(view["state"], "failed")
        self.assertIn("pilot failed", self.widget.status_label.text())
        self.assertIn("1 failed", self.widget.status_label.text())
        self.assertIn("0:00:00", self.widget.status_label.text())
        self.assertNotEqual(self.widget.failure_label.text(), "None")
        self.assertFalse(logic.pilot_gate(self.workdir)[0])

    def test_missing_result_says_so(self):
        (self.workdir / "run.log").write_text("died\n")
        self.widget.poll()
        self.assertIn("no result written", self.widget.status_label.text())
        self.assertIn("run.log", self.widget.status_label.text())

    def test_dry_run_never_touches_the_workdir(self):
        before = sorted(p.name for p in self.workdir.iterdir())
        self.widget.dry_check.setChecked(True)
        self.widget.start()
        after = sorted(p.name for p in self.workdir.iterdir())
        self.assertEqual(before, after)
        self.assertEqual(self.launches, [])
        self.assertIn("Dry run", self.widget.status_label.text())

    def test_refresh_during_a_run_does_not_spawn(self):
        self.widget.start()
        self.assertEqual(len(self.launches), 1)
        self.widget.state = "running"
        write_json(self.workdir / "run.json", {"pid": os.getpid()})
        self.widget.refresh_from_disk(force=True)
        self.widget.check_study_changes()
        self.assertEqual(len(self.launches), 1)

    def test_duplicate_start_is_refused_with_a_message(self):
        self.widget.start()
        self.assertEqual(len(self.launches), 1)
        write_json(self.workdir / "run.json", {"pid": os.getpid()})
        self.widget.state = "running"
        self.widget.pid = os.getpid()
        self.widget.start()
        self.assertEqual(len(self.launches), 1)
        self.assertIn("already active", self.widget.status_label.text())


if __name__ == "__main__":
    unittest.main()
