"""S7c integration: real headless path on a supported host.

Covers generated fixture -> single-variant ccx solve -> contact bootstrap,
deck injection and post-solve checks -> small campaign with a SIGKILL + resume.
Every test fails loudly with the command and captured output; nothing is xfail.
"""

import json
import os
import shutil
import signal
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

try:
    import FreeCAD  # noqa: F401
except Exception:
    FreeCAD = None


def _missing():
    absent = []
    if FreeCAD is None:
        absent.append("FreeCAD")
    for tool in ("ccx", "gmsh"):
        if shutil.which(tool) is None:
            absent.append(tool)
    return absent


MISSING = _missing()
SKIP_REASON = ("headless solve needs FreeCAD, ccx and gmsh; missing: %s"
               % (", ".join(MISSING) or "none"))
FIXTURE = ROOT / "tests" / "fixtures" / "study_small"
STUB = ROOT / "tools" / "stub_variant.py"
CLI = ROOT / "run_study.py"


def prepare(tmp):
    target = Path(tmp) / "study_small"
    shutil.copytree(FIXTURE, target)
    return target / "study.json"


def run(argv, timeout=300):
    result = subprocess.run(argv, cwd=str(ROOT), capture_output=True, text=True,
                            timeout=timeout)
    return result


def describe(argv, result):
    return "command: %s\nexit: %s\nstdout:\n%s\nstderr:\n%s" % (
        " ".join(str(item) for item in argv), result.returncode,
        result.stdout[-4000:], result.stderr[-4000:])


@unittest.skipIf(bool(MISSING), SKIP_REASON)
class TestHeadlessSolve(unittest.TestCase):
    def test_single_variant_real_solve(self):
        with tempfile.TemporaryDirectory() as tmp:
            study = prepare(tmp)
            workdir = Path(tmp) / "run"
            argv = python_child(CLI, "--study", str(study), "--samples", "1",
                                "--workers", "1", "--workdir", str(workdir))
            result = run(argv)
            self.assertEqual(result.returncode, 0, describe(argv, result))
            store = workdir / "study.db"
            self.assertTrue(store.is_file(), describe(argv, result))
            con = sqlite3.connect(str(store))
            try:
                rows = con.execute("select status,result_path from runs").fetchall()
            finally:
                con.close()
            self.assertEqual(len(rows), 1, rows)
            status, result_path = rows[0]
            self.assertEqual(status, "done", rows)
            payload = json.loads(Path(result_path).read_text())
            results = payload.get("results") or payload
            for key in ("max_displacement_mm", "max_stress_mpa"):
                self.assertIn(key, results, payload)
                self.assertGreater(float(results[key]), 0.0, payload)
            self.assertIn("reaction_force_N", results, payload)
            self.assertGreater(abs(float(results["reaction_force_N"][2])), 1.0, payload)


def stacked_blocks():
    """Two 20 mm boxes stacked in z (BlockB on top of BlockA), built in
    memory: the same geometry as the retired phase fixture, matching
    tests/fixtures/contact_meshes.block(z0=0) and block(z0=20) (G-099)."""
    doc = FreeCAD.newDocument("optifem_stacked_blocks")
    for name, z0 in (("BlockA", 0.0), ("BlockB", 20.0)):
        box = doc.addObject("Part::Box", name)
        box.Length = box.Width = box.Height = 20.0
        box.Placement.Base = FreeCAD.Vector(0.0, 0.0, z0)
    doc.recompute()
    return doc


@unittest.skipIf(bool(MISSING), SKIP_REASON)
class TestContactPath(unittest.TestCase):
    def test_bootstrap_injection_and_post_solve(self):
        from OptiFEM.core import contacts
        from tests.fixtures.contact_meshes import block

        doc = stacked_blocks()
        try:
            graph = contacts.propose_pairs(doc)
            self.assertTrue(graph.pairs, "contact bootstrap found no pairs")
            found = {(pair.a, pair.b) for pair in graph.above(contacts.DEFAULT_MIN_CONFIDENCE)}
            self.assertIn(("BlockA", "BlockB"), found, found)

            meshes = {"BlockA": block(z0=0.0), "BlockB": block(z0=20.0)}
            resolved = contacts.resolve(doc, graph, meshes)
            cards = contacts.contact_cards(resolved)
            self.assertTrue(any(line.startswith("*CONTACT PAIR") for line in cards), cards)
            self.assertTrue(any(line.startswith("*SURFACE INTERACTION") for line in cards), cards)
            self.assertTrue(any("CT_1_MASTER" in line for line in cards), cards)

            good = contacts.check_after_solve({"applied_load": 1000.0,
                                               "load_axis": 2,
                                               "reaction": [0.0, 0.0, -1000.0],
                                               "element_size": 5.0})
            self.assertTrue(good["ok"], good)
            self.assertEqual(good["reasons"], [], good)
            bad = contacts.check_after_solve({"applied_load": 1000.0,
                                              "load_axis": 2,
                                              "reaction": [0.0, 0.0, -500.0]})
            self.assertFalse(bad["ok"], bad)
            self.assertIn("resultant outside 2% of applied load", bad["reasons"])
        finally:
            FreeCAD.closeDocument(doc.Name)


@unittest.skipIf(bool(MISSING), SKIP_REASON)
class TestCampaignResume(unittest.TestCase):
    def test_campaign_survives_sigkill_and_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            study = prepare(tmp)
            workdir = Path(tmp) / "run"
            env = dict(os.environ, STUB_SLEEP="0.4")
            argv = python_child(CLI, "--study", str(study), "--samples", "8",
                                "--workers", "2", "--workdir", str(workdir),
                                "--stub-script", str(STUB))
            process = subprocess.Popen(argv, cwd=str(ROOT), env=env,
                                       stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL,
                                       start_new_session=True)
            store = workdir / "study.db"
            deadline = time.time() + 40
            while time.time() < deadline:
                if store.is_file():
                    counts = {}
                    try:
                        con = sqlite3.connect(str(store))
                        try:
                            ready = con.execute(
                                "select 1 from sqlite_master where type='table' "
                                "and name='runs'").fetchone()
                            if ready:
                                counts = dict(con.execute(
                                    "select status,count(*) from runs group by status"
                                ).fetchall())
                        finally:
                            con.close()
                    except sqlite3.OperationalError:
                        counts = {}
                    if counts.get("done", 0) + counts.get("running", 0) >= 2:
                        break
                time.sleep(0.2)
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            process.wait(timeout=30)

            resume = run(python_child(CLI, "--study", str(study), "--samples", "8",
                                      "--workers", "2", "--workdir", str(workdir),
                                      "--stub-script", str(STUB), "--resume"))
            self.assertEqual(resume.returncode, 0, describe(argv, resume))
            con = sqlite3.connect(str(store))
            try:
                rows = con.execute("select run_id,status from runs order by run_id").fetchall()
            finally:
                con.close()
            self.assertEqual(len(rows), 8, rows)
            self.assertEqual([row[1] for row in rows], ["done"] * 8, rows)
            self.assertEqual(len({row[0] for row in rows}), 8, rows)


if __name__ == "__main__":
    unittest.main(verbosity=2)
