"""T-210 (G-066): export resolves study.optimization.limits like --optimize."""

import csv
import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def module():
    spec = importlib.util.spec_from_file_location("run_study_t210_limits", ROOT / "run_study.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _row(run_id, disp, stress, status="done"):
    result = None
    if status == "done":
        result = {"results": {"max_displacement_mm": disp, "max_stress_mpa": stress},
                  "mesh": {}}
    return {"batch": "doe", "run_id": run_id, "run_key": "doe:%d" % run_id,
            "status": status, "failure_code": None if status == "done" else "M001",
            "reason": None if status == "done" else "M001", "param_hash": "h%d" % run_id,
            "values": {}, "variant": Path("v"), "result": result,
            "result_path": Path("r.json"), "wall_time": 1.0}


ROWS = [_row(1, 0.2, 15.0), _row(2, 3.0, 22.0), _row(3, 4.0, 10.0),
        _row(4, 1.0, 30.0), _row(5, None, None, status="failed")]


class TestExportLimits(unittest.TestCase):
    def setUp(self):
        self.m = module()
        self.m._export_rows = lambda study, workdir: [dict(r) for r in ROWS]
        self.m._mass_from_values = lambda values, study, materials=None: 0.1
        self.tmp = Path(tempfile.mkdtemp(prefix="t210-limits-"))

    def export(self, study):
        self.m._export_csv(study, self.tmp, self.tmp / "export")
        with open(self.tmp / "export" / "results.csv", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))

    def test_study_limits_reach_csv(self):
        study = {"optimization": {"limits": {"max_displacement_mm": 3.75,
                                             "max_stress_mpa": 22.5}}}
        rows = self.export(study)
        self.assertEqual({float(r["displacement_limit"]) for r in rows}, {3.75})
        self.assertEqual({float(r["stress_limit"]) for r in rows}, {22.5})
        feasible = [r["run_id"] for r in rows if r["feasible"] == "True"]
        self.assertEqual(feasible, ["1", "2"])

    def test_no_global_leak_between_calls(self):
        self.export({"optimization": {"limits": {"max_displacement_mm": 3.75,
                                                 "max_stress_mpa": 22.5}}})
        with redirect_stderr(io.StringIO()):
            rows = self.export({})
        self.assertEqual({float(r["displacement_limit"]) for r in rows},
                         {self.m.DISP_LIMIT_MM})
        self.assertEqual(self.m.DISP_LIMIT_MM, 4.0e-5)

    def test_missing_limits_fall_back_with_warning(self):
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            rows = self.export({})
        self.assertEqual({float(r["stress_limit"]) for r in rows}, {self.m.STRESS_LIMIT_MPA})
        self.assertEqual([r for r in rows if r["feasible"] == "True"], [])
        self.assertIn("WARNING", buffer.getvalue())
        self.assertIn("optimization.limits", buffer.getvalue())

    def test_schema_constraints_carry_limits(self):
        import json
        self.export({"optimization": {"limits": {"max_displacement_mm": 3.75,
                                                 "max_stress_mpa": 22.5}}})
        schema = json.loads((self.tmp / "export" / "results.schema.json").read_text())
        limits = {c["name"]: c["limit"] for c in schema["constraints"]}
        self.assertEqual(limits, {"displacement": 3.75, "stress": 22.5})


if __name__ == "__main__":
    unittest.main(verbosity=2)
