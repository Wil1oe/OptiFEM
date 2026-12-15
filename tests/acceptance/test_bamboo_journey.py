"""Acceptance (T-220, G-087): the operator chain on the bamboo-joint fixture.

pilot -> direct optimize -> export -> report, each step through the real CLI
entry point (run_study.py via runner/optifem-run when the interpreter is
FreeCAD, exactly as an operator runs it), in a temp copy of
tests/fixtures/bamboo_joint. Under tests/run_tests.py every child inherits the
isolated OPTIFEM_APPDATA, so nothing touches the operator's install.

Only the report-rendering checks (PDF via LaTeX, ParaView figures) may skip,
each with the specific reason the report itself recorded. The isolated suite
cannot see the installed TinyTeX/ParaView (they live in the real APPDATA), so
an operator can opt in explicitly: OPTIFEM_TEST_PDFLATEX and
OPTIFEM_TEST_PARAVIEW_BIN are passed as --report-pdflatex / --paraview-bin.
"""

import csv
import hashlib
import importlib.util
import json
import os
import re
import shutil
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
_spec = importlib.util.spec_from_file_location("bamboo_make", FIXTURE / "make.py")
make = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make)

try:
    import FreeCAD  # noqa: F401
except Exception:
    FreeCAD = None

PILOT_SAMPLES = 8
WORKERS = 2
OPT_SAMPLES = 12
BUDGET_S = 20 * 60
APPLIED_N = 1000.0
FAILURE_CODE = re.compile(r"^[A-Z]\d{3}$")
FIGURES = ["%s_%s.png" % (model, view) for model in ("baseline", "optimum")
           for view in ("disp", "disp_undeformed", "von_mises")]


def _missing():
    absent = []
    if FreeCAD is None:
        absent.append("FreeCAD")
    for tool in ("ccx", "gmsh"):
        if shutil.which(tool) is None:
            absent.append(tool)
    return absent


MISSING = _missing()
SKIP_REASON = ("bamboo journey needs FreeCAD, ccx and gmsh (run it with "
               "runner/optifem-run tests/run_tests.py --acceptance); missing: %s"
               % ", ".join(MISSING))


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def inside(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


@unittest.skipIf(bool(MISSING), SKIP_REASON)
class TestBambooJourney(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        keep = os.environ.get("OPTIFEM_KEEP_JOURNEY")
        base = keep if keep and os.path.isdir(keep) else None
        cls.tmp = Path(tempfile.mkdtemp(prefix="optifem-bamboo-journey-", dir=base))
        cls.paths = make.copy_fixture(cls.tmp / "study")
        cls.study_path = cls.paths["study"]
        cls.study = json.loads(cls.study_path.read_text(encoding="utf-8"))
        cls.disp_limit, cls.stress_limit = make.study_limits(cls.study)
        cls.workdir = cls.tmp / "study" / "run"
        cls.export_dir = cls.workdir / "export"
        cls.report_dir = cls.workdir / "report"
        cls.model_sha_before = sha256(cls.paths["model"])
        cls.fixture_sha_before = sha256(FIXTURE / "test-1.FCStd")
        cls.steps = []
        cls.failed_step = None
        started = time.time()
        study = str(cls.study_path)
        workdir = str(cls.workdir)
        plan = [
            ("pilot", ["--study", study, "--workdir", workdir,
                       "--samples", str(PILOT_SAMPLES), "--workers", str(WORKERS),
                       "--timeout", "1800", "--json"], 1800),
            ("optimize", ["--study", study, "--workdir", workdir, "--optimize",
                          "--optimize-samples", str(OPT_SAMPLES),
                          "--optimize-workers", str(WORKERS)], 1800),
            ("export", ["--study", study, "--workdir", workdir, "--export",
                        "--export-dir", str(cls.export_dir)], 900),
            ("report", ["--report", "--export-dir", str(cls.export_dir),
                        "--report-dir", str(cls.report_dir),
                        "--report-backend", "auto", "--paraview", "auto"]
             + cls.report_tool_args(), 1800),
        ]
        for name, args, timeout in plan:
            argv = python_child(ROOT / "run_study.py", *args)
            begin = time.time()
            try:
                proc = subprocess.run(argv, cwd=str(ROOT), capture_output=True,
                                      text=True, timeout=timeout)
                code, out, err = proc.returncode, proc.stdout, proc.stderr
            except subprocess.TimeoutExpired as exc:
                code, out, err = "timeout", str(exc.stdout or ""), str(exc.stderr or "")
            cls.steps.append({"step": name, "exit": code,
                              "wall_s": round(time.time() - begin, 1),
                              "stdout": out[-4000:], "stderr": err[-4000:]})
            if code != 0:
                cls.failed_step = name
                break
        cls.total_s = round(time.time() - started, 1)
        if cls.failed_step and cls.steps:
            # G-137: the memory guard refusing a step is a SKIP, not a failure.
            last = cls.steps[-1]
            if envguard.guard_refusal(last["stderr"]) or envguard.guard_refusal(last["stdout"]):
                if not os.environ.get("OPTIFEM_KEEP_JOURNEY"):
                    shutil.rmtree(cls.tmp, ignore_errors=True)
                envguard.skip_if_guard_refused(last["stderr"], last["stdout"])
        print("BAMBOO_JOURNEY " + json.dumps(
            {"total_s": cls.total_s, "tmp": str(cls.tmp),
             "steps": [{k: s[k] for k in ("step", "exit", "wall_s")} for s in cls.steps]},
            sort_keys=True), file=sys.stderr)

    @staticmethod
    def report_tool_args():
        """Explicit opt-in tool paths (never discovered from the real install)."""
        args = []
        if os.environ.get("OPTIFEM_TEST_PDFLATEX"):
            args += ["--report-pdflatex", os.environ["OPTIFEM_TEST_PDFLATEX"]]
        if os.environ.get("OPTIFEM_TEST_PARAVIEW_BIN"):
            args += ["--paraview-bin", os.environ["OPTIFEM_TEST_PARAVIEW_BIN"]]
        return args

    @classmethod
    def tearDownClass(cls):
        if os.environ.get("OPTIFEM_KEEP_JOURNEY"):
            print("BAMBOO_JOURNEY kept %s" % cls.tmp, file=sys.stderr)
            return
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- helpers -------------------------------------------------------
    def require(self, name):
        for step in self.steps:
            if step["step"] == name:
                self.assertEqual(step["exit"], 0, "%s failed (exit %s)\nstdout:\n%s\nstderr:\n%s"
                                 % (name, step["exit"], step["stdout"], step["stderr"]))
                return step
        self.fail("%s did not run; first failing step: %s\n%s" % (
            name, self.failed_step,
            "\n".join("%s exit %s\n%s" % (s["step"], s["exit"], s["stderr"][-2000:])
                      for s in self.steps if s["exit"] != 0)))

    def load(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def completed_results(self):
        found = []
        for path in sorted(self.workdir.rglob("variants/*/run/result.json")):
            payload = self.load(path)
            if payload.get("status") == "ok":
                found.append((path, payload))
        return found

    def report_manifest(self):
        self.require("report")
        return self.load(self.report_dir / "report_manifest.json")

    # -- pilot ---------------------------------------------------------
    def test_01_pilot_completes_with_failure_taxonomy(self):
        self.require("pilot")
        summary = self.load(self.workdir / "summary.json")
        self.assertEqual(summary["samples"], PILOT_SAMPLES)
        self.assertGreaterEqual(summary["completed"], PILOT_SAMPLES - 1, summary.get("counts"))
        self.assertEqual(summary["pending"], 0)
        for variant in summary["variants"]:
            if variant["status"] == "done":
                continue
            code = variant.get("failure_code") or ""
            self.assertRegex(code, FAILURE_CODE,
                             "failed pilot run without a taxonomy code: %r" % variant)
            self.assertTrue(variant.get("message") or variant.get("exception"), variant)
        self.assertTrue(summary["source_unchanged"])

    def test_02_reaction_balances_load_on_every_completed_run(self):
        self.require("optimize")
        results = self.completed_results()
        self.assertGreaterEqual(len(results), PILOT_SAMPLES - 1)
        bad = []
        for path, payload in results:
            reaction = payload["results"]["reaction_force_N"]
            if abs(reaction[0] - APPLIED_N) > 0.02 * APPLIED_N:
                bad.append("%s: reaction X %r" % (path.relative_to(self.workdir), reaction))
        self.assertEqual(bad, [], "reaction X must be +1000 N +-2%%:\n%s" % "\n".join(bad))

    # -- optimize ------------------------------------------------------
    def test_03_selection_is_direct_from_study(self):
        self.require("optimize")
        optimization = self.load(self.workdir / "optimization.json")
        self.assertEqual(optimization["status"], "passed")
        self.assertEqual(optimization["selection_mode"], "direct")
        self.assertEqual(optimization["selection_source"], "study")
        self.assertEqual(optimization["constraints"],
                         {"max_displacement_mm": self.disp_limit,
                          "max_stress_mpa": self.stress_limit})

    def test_04_chosen_is_feasible_and_verified_on_finer_mesh(self):
        self.require("optimize")
        optimization = self.load(self.workdir / "optimization.json")
        chosen = optimization["chosen"]
        self.assertTrue(chosen["feasible"])
        self.assertLessEqual(chosen["max_stress_mpa"], self.stress_limit)
        self.assertLessEqual(chosen["max_displacement_mm"], self.disp_limit)
        self.assertGreaterEqual(optimization["fea"]["verify_ok"], 1)
        # The chosen point is the verified run: find its verify variant.
        sys.path.insert(0, str(ROOT / "Mod"))
        from OptiFEM.core import study_db
        digest = study_db.canonical_hash(chosen["values"])
        verify = [path for path in self.workdir.glob("verify*/variants/%s/job.json" % digest[:16])]
        self.assertTrue(verify, "no verify run for the chosen hash %s" % digest[:12])
        job = self.load(verify[0])
        study_size = float(self.study["mesh"]["size"])
        self.assertLess(float(job["mesh"]["size"]), study_size,
                        "verification mesh %r is not finer than the study mesh %r"
                        % (job["mesh"], study_size))
        result = self.load(verify[0].parent / "run" / "result.json")
        self.assertEqual(result["status"], "ok")
        self.assertAlmostEqual(result["results"]["max_stress_mpa"],
                               chosen["max_stress_mpa"], places=9)
        doe = self.workdir / "doe" / "variants" / digest[:16] / "run" / "result.json"
        self.assertTrue(doe.is_file(), "chosen point is not a DOE row")
        self.assertGreater(result["mesh"]["elements"], self.load(doe)["mesh"]["elements"])

    # -- export --------------------------------------------------------
    def test_05_export_manifest_has_relative_links(self):
        self.require("export")
        manifest = self.load(self.export_dir / "export_manifest.json")
        self.assertIn("workdir_rel", manifest)
        self.assertIn("study_rel", manifest)
        self.assertEqual((self.export_dir / manifest["workdir_rel"]).resolve(),
                         self.workdir.resolve())
        self.assertEqual((self.export_dir / manifest["study_rel"]).resolve(),
                         self.study_path.resolve())
        self.assertEqual(manifest["source_sha256_before"], manifest["source_sha256_after"])
        self.assertEqual(manifest["pvd_order"][0], "baseline")
        self.assertEqual(manifest["pvd_order"][-1], "optimum")
        self.assertTrue((self.export_dir / "model_optimum.FCStd").is_file())

    def test_06_results_csv_uses_study_limits(self):
        self.require("export")
        with (self.export_dir / "results.csv").open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            header = list(reader.fieldnames)
            rows = list(reader)
        self.assertEqual(header, make.load_golden()["values"]["results_csv_header"])
        self.assertTrue(rows)
        limits = sorted({(row["displacement_limit"], row["stress_limit"]) for row in rows})
        self.assertEqual([(float(d), float(s)) for d, s in limits],
                         [(self.disp_limit, self.stress_limit)])
        for row in rows:
            self.assertNotIn(row["displacement_limit"], ("4e-05", "1.0"))
            self.assertNotIn(row["stress_limit"], ("4e-05", "1.0"))
        batches = {row["batch"] for row in rows}
        self.assertIn("doe", batches)
        self.assertTrue(any(name.startswith("verify") for name in batches), batches)

    # -- report --------------------------------------------------------
    def report_text(self, manifest):
        used = manifest.get("backend_used")
        if used == "latex":
            tex = self.report_dir / "report.tex"
            self.assertTrue(tex.is_file(), "LaTeX backend without report.tex")
            return tex.read_text(encoding="utf-8")
        html = Path((manifest.get("html") or {}).get("path") or self.report_dir / "report.html")
        if not html.is_absolute():
            html = self.report_dir / html
        self.assertTrue(html.is_file(), "no report.html for backend %r" % used)
        return html.read_text(encoding="utf-8")

    def test_07_report_has_selection_and_data_sources(self):
        manifest = self.report_manifest()
        used = manifest.get("backend_used")
        self.assertIn(used, ("latex", "html"), manifest.get("latex_reason"))
        text = self.report_text(manifest)
        self.assertIn("Selection", text)
        self.assertIn("Data sources", text)
        self.assertIn("Selection mode: direct", text)
        sources = manifest.get("sources") or {}
        for key in ("optimization", "study"):
            item = sources.get(key) or {}
            self.assertTrue(item.get("path"), sources)
            path = Path(item["path"])
            if not path.is_absolute():
                path = self.report_dir / path
            self.assertTrue(path.is_file(), "%s source missing: %s" % (key, path))
            self.assertTrue(inside(path, self.tmp),
                            "%s source %s is outside the temp copy %s" % (key, path, self.tmp))
        self.assertFalse(sources.get("fallback"), sources)

    def test_08_report_pdf_when_latex_available(self):
        manifest = self.report_manifest()
        if manifest.get("backend_used") != "latex":
            self.skipTest("LaTeX unavailable for the report (HTML written instead): %s"
                          % (manifest.get("latex_reason") or "pdflatex not resolved").strip()[:240])
        pdf = self.report_dir / "report.pdf"
        self.assertTrue(pdf.is_file())
        self.assertGreater(pdf.stat().st_size, 1000)

    def test_09_paraview_figures_when_available(self):
        manifest = self.report_manifest()
        info = manifest.get("paraview") or {}
        if not info.get("available"):
            self.skipTest("ParaView unavailable for the report: %s"
                          % str(info.get("reason") or "no reason recorded")[:240])
        figures = self.report_dir / "figures"
        missing = [name for name in FIGURES
                   if not (figures / name).is_file() or (figures / name).stat().st_size == 0]
        self.assertEqual(missing, [])

    # -- whole journey -------------------------------------------------
    def test_10_sources_unchanged_and_budget(self):
        self.require("report")
        self.assertEqual(sha256(self.paths["model"]), self.model_sha_before)
        self.assertEqual(sha256(FIXTURE / "test-1.FCStd"), self.fixture_sha_before)
        self.assertLessEqual(self.total_s, BUDGET_S,
                             "journey took %.0f s (budget %d s)" % (self.total_s, BUDGET_S))


if __name__ == "__main__":
    unittest.main(verbosity=2)
