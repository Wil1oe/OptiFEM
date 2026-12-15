"""Acceptance (T-253, S7-ACC-001): SPECIFICATION 11.4 criteria the journey
does not cover.

- Deterministic results across two runs with the same seed: two identical
  campaigns on the bamboo-joint fixture give the same rows (parameters,
  status, failure code, signature) and the same solver results once the
  volatile bookkeeping (times, paths, pids, resources) is dropped.
- Resume works after cancel: a detached campaign stopped part-way through
  with --stop resumes with --resume to the full sample count, keeps one row
  per sample and does not re-solve the samples finished before the stop.

Both run the real CLI (run_study.py through runner/optifem-run under FreeCAD)
in a temp copy of tests/fixtures/bamboo_joint. A memory-guard refusal is a
SKIP (G-137), never a failure; the guard is never bypassed.
"""

import hashlib
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from runner.childcmd import python_child  # noqa: E402
from tests import envguard  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "bamboo_joint"
_spec = importlib.util.spec_from_file_location("bamboo_make_t253", FIXTURE / "make.py")
make = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make)

try:
    import FreeCAD  # noqa: F401
except Exception:
    FreeCAD = None

DET_SAMPLES = 4
RESUME_SAMPLES = 10
SEED = 7
STEP_TIMEOUT_S = 1800
# Bookkeeping that differs between two runs by design (measured in T-253:
# only run_token differed between two identical container campaigns).
VOLATILE = frozenset(("run_token", "wall_time", "wall_s", "elapsed_s", "resources",
                      "started_at", "finished_at", "created_utc", "updated_utc"))
# A region of the fixture where every design meshes (T-253 measured M001 for
# bores OD - 2 x wall below ~31 mm, the Sketch002 circle; README "Known model
# note"), so determinism compares solved results, not only failure codes.
RANGES = {"Bamboo_OD": (60.0, 90.0), "Bamboo_Wall_Thickness": (5.0, 12.0)}


def _missing():
    absent = []
    if FreeCAD is None:
        absent.append("FreeCAD")
    for tool in ("ccx", "gmsh"):
        if shutil.which(tool) is None:
            absent.append(tool)
    return absent


MISSING = _missing()
SKIP_REASON = ("release criteria need FreeCAD, ccx and gmsh (run them with "
               "runner/optifem-run tests/run_tests.py --acceptance); missing: %s"
               % ", ".join(MISSING))


def volatile(key):
    return str(key) in VOLATILE


def scientific(value):
    """The result with the run bookkeeping dropped (recursively)."""
    if isinstance(value, dict):
        return {key: scientific(item) for key, item in sorted(value.items())
                if not volatile(key)}
    if isinstance(value, list):
        return [scientific(item) for item in value]
    return value


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def cli(*args, timeout=STEP_TIMEOUT_S):
    argv = python_child(ROOT / "run_study.py", *[str(item) for item in args])
    proc = subprocess.run(argv, cwd=str(ROOT), capture_output=True, text=True,
                          timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def rows(workdir):
    con = sqlite3.connect(str(Path(workdir) / "study.db"))
    try:
        return sorted(con.execute(
            "select param_hash, parameters, status, failure_code, signature from runs"))
    finally:
        con.close()


def results(workdir):
    found = {}
    for path in sorted(Path(workdir).rglob("variants/*/run/result.json")):
        found[path.parent.parent.name] = json.loads(path.read_text(encoding="utf-8"))
    return found


def status(workdir):
    """--status as one JSON document (--json-out: stdout may carry banners)."""
    target = Path(workdir).parent / ("status-%d.json" % int(time.time() * 1000))
    code, out, err = cli("--status", "--json", "--json-out", target, "--workdir", workdir,
                         timeout=120)
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "error", "exit": code, "stdout": out[-400:], "stderr": err[-400:]}
    finally:
        try:
            target.unlink()
        except OSError:
            pass


@unittest.skipIf(bool(MISSING), SKIP_REASON)
class TestReleaseCriteria(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="optifem-release-criteria-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.paths = make.copy_fixture(self.tmp / "study")
        self.study = str(self.paths["study"])
        data = json.loads(Path(self.study).read_text(encoding="utf-8"))
        for parameter in data["parameters"]:
            if parameter.get("id") in RANGES:
                parameter["min"], parameter["max"] = RANGES[parameter["id"]]
        Path(self.study).write_text(json.dumps(data, indent=1), encoding="utf-8")
        self.model_sha = sha256(self.paths["model"])

    def campaign(self, workdir, samples, workers=2, extra=()):
        code, out, err = cli("--study", self.study, "--workdir", workdir,
                             "--samples", samples, "--workers", workers,
                             "--seed", SEED, "--json", *extra)
        if code != 0:
            envguard.skip_if_guard_refused(err, out)
        self.assertEqual(code, 0, "campaign failed (exit %s)\nstdout:\n%s\nstderr:\n%s"
                         % (code, out[-3000:], err[-3000:]))
        return out, err

    def test_two_campaigns_with_the_same_seed_are_identical(self):
        first, second = self.tmp / "detA", self.tmp / "detB"
        self.campaign(first, DET_SAMPLES)
        self.campaign(second, DET_SAMPLES)
        rows_a, rows_b = rows(first), rows(second)
        self.assertEqual(len(rows_a), DET_SAMPLES)
        self.assertEqual(rows_a, rows_b)
        res_a, res_b = results(first), results(second)
        self.assertEqual(sorted(res_a), sorted(res_b))
        self.assertEqual([row[2] for row in rows_a], ["done"] * DET_SAMPLES, rows_a)
        self.assertEqual(sum(1 for r in res_a.values() if r.get("status") == "ok"),
                         DET_SAMPLES)
        for key in res_a:
            self.assertEqual(scientific(res_a[key]), scientific(res_b[key]), key)
        self.assertEqual(sha256(self.paths["model"]), self.model_sha)

    def test_resume_after_cancel_finishes_without_resolving(self):
        workdir = self.tmp / "resume"
        code, out, err = cli("--study", self.study, "--workdir", workdir,
                             "--samples", RESUME_SAMPLES, "--workers", 1,
                             "--seed", SEED, "--detach", timeout=300)
        self.assertEqual(code, 0, "detach failed\n%s\n%s" % (out[-2000:], err[-2000:]))
        deadline = time.time() + STEP_TIMEOUT_S
        payload = {}
        while time.time() < deadline:
            payload = status(workdir)
            if int(payload.get("done") or 0) >= 2 or payload.get("state") in (
                    "done", "error", "stalled", "failed", "refused"):
                break
            time.sleep(3)
        if payload.get("state") in ("refused", "failed", "error"):
            log = (workdir / "campaign" / "campaign.log")
            text = log.read_text(errors="replace") if log.is_file() else ""
            envguard.skip_if_guard_refused(text, json.dumps(payload))
        self.assertGreaterEqual(int(payload.get("done") or 0), 2, payload)
        code, out, err = cli("--stop", "--workdir", workdir, timeout=300)
        self.assertEqual(code, 0, "stop failed\n%s\n%s" % (out[-2000:], err[-2000:]))
        stopped = rows(workdir)
        done_before = {row[0] for row in stopped if row[2] == "done"}
        self.assertTrue(done_before)
        self.assertLess(len(done_before), RESUME_SAMPLES,
                        "the campaign finished before the stop; nothing to resume")
        before = {key: sha256(path) for key, path in (
            (p.parent.parent.name, p) for p in workdir.rglob("variants/*/run/result.json"))}
        self.campaign(workdir, RESUME_SAMPLES, workers=1, extra=("--resume",))
        final = rows(workdir)
        hashes = [row[0] for row in final]
        self.assertEqual(len(hashes), RESUME_SAMPLES, final)
        self.assertEqual(len(set(hashes)), RESUME_SAMPLES, "duplicate rows after resume")
        self.assertTrue(all(row[2] in ("done", "failed") for row in final), final)
        for key, digest in before.items():
            path = next(workdir.rglob("variants/%s/run/result.json" % key))
            self.assertEqual(sha256(path), digest, "%s was re-solved on resume" % key)
        self.assertEqual(sha256(self.paths["model"]), self.model_sha)


if __name__ == "__main__":
    unittest.main(verbosity=2)
