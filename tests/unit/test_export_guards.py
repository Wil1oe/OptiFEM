"""T-136: actionable export/report guards instead of KeyError."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def run_study_module():
    spec = importlib.util.spec_from_file_location("run_study_t136", ROOT / "run_study.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestExportGuards(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t136-"))
        self.workdir = self.tmp / "test-opt"
        self.workdir.mkdir()
        self.m = run_study_module()
        self.study = self.tmp / "study.json"

    def artifact(self, payload):
        (self.workdir / "optimization.json").write_text(json.dumps(payload))

    def test_missing_optimization_is_actionable(self):
        with self.assertRaises(self.m.ExportError) as ctx:
            self.m.export_study(self.study, self.workdir)
        message = str(ctx.exception)
        self.assertIn("optimization.json", message)
        self.assertIn("--optimize", message)
        self.assertFalse((self.workdir / "export").exists())

    def test_rejected_artifact_names_status_and_reason(self):
        self.artifact({"status": "rejected", "reason": "holdout R2 < 0.80"})
        with self.assertRaises(self.m.ExportError) as ctx:
            self.m.export_study(self.study, self.workdir)
        message = str(ctx.exception)
        self.assertIn("rejected", message)
        self.assertIn("holdout R2 < 0.80", message)
        self.assertIn("no chosen optimum", message)
        self.assertFalse((self.workdir / "export").exists())

    def test_passed_artifact_without_chosen_is_actionable(self):
        self.artifact({"status": "passed", "reason": "fewer than 1 verified feasible Pareto points"})
        with self.assertRaises(self.m.ExportError) as ctx:
            self.m.export_study(self.study, self.workdir)
        message = str(ctx.exception)
        self.assertIn("passed", message)
        self.assertIn("no chosen optimum", message)
        self.assertIn("fewer than 1 verified feasible Pareto points", message)

    def test_invalid_json_is_actionable(self):
        (self.workdir / "optimization.json").write_text("{not json")
        with self.assertRaises(self.m.ExportError) as ctx:
            self.m.export_study(self.study, self.workdir)
        self.assertIn("not valid JSON", str(ctx.exception))

    def test_report_without_manifest_is_actionable(self):
        from OptiFEM.core import report
        export_dir = self.tmp / "export"
        export_dir.mkdir()
        with self.assertRaises(RuntimeError) as ctx:
            report.load_report_data(export_dir)
        message = str(ctx.exception)
        self.assertIn("export_manifest.json", message)
        self.assertIn("--export", message)
        with self.assertRaises(RuntimeError):
            report.build_report(export_dir, self.tmp / "report")


if __name__ == "__main__":
    unittest.main()
