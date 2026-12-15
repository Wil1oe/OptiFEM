"""Packaging checksums must agree (T-180; current-release check repointed to SHA256SUMS in T-206)."""

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUILDER = ROOT / "tools" / "build_release.py"
PYTHON = shutil.which("python3") or sys.executable


def run_builder(*args):
    return subprocess.run([PYTHON, str(BUILDER), *args],
                          cwd=str(ROOT), capture_output=True, text=True,
                          timeout=180)


class TestReleaseChecksum(unittest.TestCase):
    def build(self):
        tmp = Path(tempfile.mkdtemp(prefix="release-check-"))
        out = tmp / "optifem-v1.zip"
        result = run_builder("--out", str(out), "--stage", str(tmp / "stage"))
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        return out

    def test_builder_writes_a_matching_manifest(self):
        out = self.build()
        sums = out.parent / "SHA256SUMS"
        self.assertTrue(sums.is_file(), sums)
        sha = hashlib.sha256(out.read_bytes()).hexdigest()
        line = sums.read_text(encoding="utf-8").strip()
        self.assertIn(sha, line)
        self.assertIn(str(out), line)
        checked = subprocess.run(["sha256sum", "-c", str(sums)],
                                 cwd=str(out.parent), capture_output=True,
                                 text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_check_accepts_and_rejects_the_report_block(self):
        out = self.build()
        sha = hashlib.sha256(out.read_bytes()).hexdigest()
        files = len([name for name in zipfile.ZipFile(out).namelist()
                     if not name.endswith("/")])
        report = out.parent / "report.json"
        report.write_text(json.dumps({"package": {
            "sha256": sha, "bytes": out.stat().st_size, "files": files}}))
        good = run_builder("--check", "--out", str(out), "--report", str(report))
        self.assertEqual(good.returncode, 0, good.stderr)
        report.write_text(json.dumps({"package": {
            "sha256": "0" * 64, "bytes": out.stat().st_size, "files": files}}))
        bad = run_builder("--check", "--out", str(out), "--report", str(report))
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("FAIL", bad.stderr)

    def test_current_release_matches_its_sums(self):
        """dist/optifem-v1.zip must match dist/SHA256SUMS from the same build."""
        out = ROOT / "dist" / "optifem-v1.zip"
        if not out.is_file():
            self.skipTest("no release artifact at dist/optifem-v1.zip")
        sums = out.parent / "SHA256SUMS"
        self.assertTrue(sums.is_file(), "artifact present but %s is missing" % sums)
        lines = [line for line in sums.read_text(encoding="utf-8").splitlines()
                 if line.strip()]
        self.assertEqual(len(lines), 1, lines)
        recorded, listed = lines[0].split(None, 1)
        self.assertEqual(Path(listed.strip()).name, out.name, lines[0])
        self.assertEqual(recorded, hashlib.sha256(out.read_bytes()).hexdigest(),
                         "dist/SHA256SUMS is stale for dist/optifem-v1.zip")
        result = run_builder("--check", "--out", str(out))
        self.assertEqual(result.returncode, 0, result.stderr[-800:])

if __name__ == "__main__":
    unittest.main(verbosity=2)
