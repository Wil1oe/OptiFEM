"""T-106: ccx exit codes map to explicit failures with a solver tail."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import runner  # noqa: E402


class TestExitCodes(unittest.TestCase):
    def test_segfault_is_s005(self):
        self.assertEqual(runner.classify_failure("", 139), "S005")
        self.assertEqual(runner.classify_failure("", 134), "S005")
        self.assertEqual(runner.classify_failure("", -11), "S005")

    def test_deck_rejection_is_s004(self):
        self.assertEqual(runner.classify_failure("", 201), "S004")

    def test_known_patterns_still_win_for_other_codes(self):
        # Use a real needle from the table rather than guessing the wording.
        needle = None
        for code, needles in runner.FAILURE_PATTERNS:
            if code == "S001" and needles:
                needle = needles[0]
                break
        self.assertIsNotNone(needle, "S001 has no pattern")
        self.assertEqual(runner.classify_failure("x %s x" % needle, 1), "S001")
        self.assertEqual(runner.classify_failure("", 0), "UNKNOWN")

    def test_messages_name_the_failure(self):
        self.assertIn("exit 201", runner.FAILURE_MESSAGES["S004"])
        self.assertIn("exit 139", runner.FAILURE_MESSAGES["S005"])

    def test_solver_tail_reaches_the_message(self):
        import json, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.json"
            path.write_text(json.dumps({
                "status": "failed", "failure_code": "S005",
                "error": {"type": "SolverError", "message": "ccx failed (exit 139)"},
                "solver": {"returncode": 139,
                           "tail": "*ELASTIC, TYPE=ORTHO\nSegmentation fault"}}))
            text = runner._result_exception(path)
        self.assertIn("SolverError", text)
        self.assertIn("solver tail", text)
        self.assertIn("Segmentation fault", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
