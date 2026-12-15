"""S7f status contract: --json-out file, banner tolerance, missing manifest."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from tests.status_contract import parse_status_output, read_status  # noqa: E402

CLI = ROOT / "run_study.py"
BANNER = ("Adding snap-specific PYTHONPATH to sys.path: "
          "/snap/freecad/common/.local/lib/python3.12/site-packages")


def run_status(workdir, out, env=None):
    return subprocess.run(
        [sys.executable, str(CLI), "--status", "--json", "--json-out", str(out),
         "--workdir", str(workdir)],
        capture_output=True, text=True, timeout=60,
        env=dict(os.environ, **(env or {})))


class TestStatusContract(unittest.TestCase):
    def test_banner_does_not_affect_file_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp) / "run"
            (workdir / "campaign").mkdir(parents=True)
            (workdir / "campaign" / "lock.json").write_text(json.dumps(
                {"pid": 999999, "pgid": 0, "workdir": str(workdir),
                 "study_db": str(workdir / "study.db"), "started_at": "x",
                 "token": "stale"}))
            out = Path(tmp) / "status.json"
            result = run_status(workdir, out, env={"OPTIFEM_TEST_BANNER": "1"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(BANNER, result.stdout)
            payload = read_status(out)
            self.assertEqual(payload["state"], "stalled")
            # stdout itself is banner+JSON; file is the primary contract.
            self.assertIn('"state": "stalled"', result.stdout)

    def test_missing_manifest_is_exit_1_with_stderr_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp) / "empty"
            workdir.mkdir()
            out = Path(tmp) / "status.json"
            result = run_status(workdir, out)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("no campaign manifest", result.stderr)
            self.assertFalse(out.exists(), "no payload file on failure")

    def test_fallback_parser_accepts_banner_then_json(self):
        text = BANNER + "\n" + json.dumps({"state": "running", "done": 2}) + "\n"
        self.assertEqual(parse_status_output(text)["state"], "running")

    def test_fallback_parser_rejects_non_json(self):
        with self.assertRaises(ValueError):
            parse_status_output("no json here\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
