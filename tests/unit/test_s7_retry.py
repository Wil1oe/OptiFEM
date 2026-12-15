"""S7g: bounded retry semantics and actionable failure messages."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import runner  # noqa: E402
from runner.childcmd import python_child  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "study_small"
STUB = ROOT / "tools" / "stub_retry.py"


class RetryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.study = self.dir / "study_small"
        shutil.copytree(FIXTURE, self.study)
        self.workdir = self.dir / "run"
        self.counter = self.dir / "counter.txt"

    def tearDown(self):
        self.tmp.cleanup()

    def run_batch(self, mode, retries=2, fails=1):
        env_backup = dict(os.environ)
        os.environ.update({"STUB_RETRY_MODE": mode,
                           "STUB_RETRY_COUNTER": str(self.counter),
                           "STUB_FAIL_TIMES": str(fails)})
        try:
            return runner.run_batch(
                self.study / "study.json", samples=1, workers=1, seed=0,
                workdir=self.workdir, command=python_child(STUB),
                stub=True, timeout=30, retries=retries, retry_backoff=0.01)
        finally:
            os.environ.clear()
            os.environ.update(env_backup)

    def rows(self):
        con = sqlite3.connect(str(self.workdir / "study.db"))
        con.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in con.execute("select * from runs order by run_id")]
        finally:
            con.close()

    def variant_dirs(self):
        return [p for p in (self.workdir / "variants").iterdir() if p.is_dir()]


class TestRetrySemantics(RetryCase):
    def test_transient_then_success(self):
        summary = self.run_batch("transient", retries=2, fails=1)
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["status"], "done", rows)
        self.assertEqual(rows[0]["attempt"], 2, rows)
        self.assertEqual(summary["completed"], 1, summary)
        self.assertEqual(summary["failed"], 0, summary)
        self.assertEqual(len(self.variant_dirs()), 1)
        self.assertEqual(int(self.counter.read_text()), 2)

    def test_exhausted_retries(self):
        summary = self.run_batch("always", retries=2)
        rows = self.rows()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["status"], "failed", rows)
        self.assertEqual(rows[0]["failure_code"], "M001", rows)
        self.assertEqual(rows[0]["attempt"], 3, rows)
        self.assertEqual(summary["failed"], 1, summary)
        self.assertEqual(len(self.variant_dirs()), 1, "no duplicate run dirs")
        self.assertEqual(int(self.counter.read_text()), 3)

    def test_non_retryable_stops_immediately(self):
        summary = self.run_batch("deterministic", retries=3)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["failure_code"], "G001")
        self.assertEqual(rows[0]["attempt"], 1, "deterministic failure must not retry")
        self.assertEqual(int(self.counter.read_text()), 1)
        self.assertEqual(summary["failed"], 1)

    def test_zero_retries_keeps_attempt_one(self):
        self.run_batch("always", retries=0)
        rows = self.rows()
        self.assertEqual(rows[0]["attempt"], 1)
        self.assertEqual(rows[0]["status"], "failed")


class TestFailureMessages(unittest.TestCase):
    def test_five_codes_are_actionable(self):
        expectations = {
            "G001": ["Recompute", "model"],
            "M001": ["Gmsh", "mesh"],
            "S002": ["timeout", "killed"],
            "C001": ["Contact", "pairs"],
            "S003": ["parse", "frd"],
        }
        for code, needles in expectations.items():
            message = runner.failure_message(code, command="ccx job.inp",
                                             path="/tmp/run/worker.log", exit_code=1)
            for needle in needles:
                self.assertIn(needle.lower(), message.lower(), (code, message))
            self.assertIn("command: ccx job.inp", message)
            self.assertIn("path: /tmp/run/worker.log", message)
            self.assertIn("exit: 1", message)

    def test_unknown_code_is_labeled_not_bare(self):
        message = runner.failure_message("UNKNOWN", detail="boom")
        self.assertIn("Unclassified failure", message)
        self.assertIn("worker.log", message)

    def test_retryable_classification(self):
        for code in ("M001", "S001", "S002", "S003"):
            self.assertTrue(runner.is_retryable(code), code)
        for code in ("G001", "P001", "M002", "C002", "UNKNOWN"):
            self.assertFalse(runner.is_retryable(code), code)


if __name__ == "__main__":
    unittest.main(verbosity=2)
