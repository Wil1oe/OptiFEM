"""T-148: rejected optimization artifacts must carry FEA counts."""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

_spec = importlib.util.spec_from_file_location("run_study_t148", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_study)


def record(ok):
    return {"ok": ok, "values": {}, "result": {"results": {}}, "peak_rss": 1}


class TestRejectionArtifact(unittest.TestCase):
    def test_rejection_carries_fea_counts(self):
        records = [record(True), record(True), record(False)]
        holdout = {"mass": {"r2": 0.99}, "stress": {"r2": 0.61},
                   "displacement": {"r2": 0.93}}
        artifact = run_study._rejection_artifact(holdout, 0.61, records)
        self.assertEqual(artifact["status"], "rejected")
        self.assertEqual(artifact["reason"], "holdout R2 < 0.80")
        self.assertEqual(artifact["gate_r2"], 0.61)
        self.assertEqual(artifact["holdout"], holdout)
        self.assertIsNotNone(artifact["fea"])
        for key in ("doe_runs", "doe_ok", "doe_failed", "infill", "verify_runs", "verify_ok"):
            self.assertIn(key, artifact["fea"])
        self.assertEqual(artifact["fea"]["doe_runs"], 3)
        self.assertEqual(artifact["fea"]["doe_ok"], 2)
        self.assertEqual(artifact["fea"]["doe_failed"], 1)
        self.assertEqual(artifact["fea"]["infill"], [])
        self.assertEqual(artifact["fea"]["verify_runs"], 0)
        self.assertEqual(artifact["failed_count"], 1)
        self.assertEqual(artifact["failed_count"], artifact["fea"]["doe_failed"])

    def test_rejection_without_failures(self):
        artifact = run_study._rejection_artifact({"stress": {"r2": 0.5}}, 0.5,
                                                 [record(True), record(True)])
        self.assertEqual(artifact["failed_count"], 0)
        self.assertEqual(artifact["fea"]["doe_failed"], 0)

    def test_fea_summary_counts_verify_runs(self):
        summary = run_study._fea_summary([record(True)], [{"batch": 3}],
                                         [record(True), record(False)])
        self.assertEqual(summary["infill"], [{"batch": 3}])
        self.assertEqual(summary["verify_runs"], 2)
        self.assertEqual(summary["verify_ok"], 1)


if __name__ == "__main__":
    unittest.main()
