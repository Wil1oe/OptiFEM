"""T-212 (G-061): the CLI resolves optimization.selection like the Run tab.

Order: --selection flag, study.optimization.selection, the 'selection' key of
study-ui-settings.json beside the study, then 'surrogate'. The CLI never writes
study.json for this and records selection_source in optimization.json.
"""

import contextlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import study as study_mod  # noqa: E402

_spec = importlib.util.spec_from_file_location("run_study_t212", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_study)


def make_study(selection=None):
    data = study_mod.empty_study("t212", "model.FCStd")
    data["parameters"] = [
        {"id": "A", "label": "A", "type": "continuous", "unit": "mm",
         "min": 1.0, "max": 3.0, "value": 2.0,
         "binding": {"kind": "property", "object": "Body", "property": "Length"}},
    ]
    data["parts"] = [{"name": "Body", "material": "Steel"}]
    data["optimization"] = {"limits": {"max_displacement_mm": 5.0,
                                       "max_stress_mpa": 30.0}}
    if selection is not None:
        data["optimization"]["selection"] = selection
    return data


class StudyDir(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t212-"))
        self.study_path = self.tmp / "study.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, study, ui=None):
        self.study_path.write_text(json.dumps(study, indent=2) + "\n", encoding="utf-8")
        if ui is not None:
            (self.tmp / "study-ui-settings.json").write_text(json.dumps(ui), encoding="utf-8")

    def resolve(self, study, flag=None):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            result = run_study.resolve_selection(study, self.study_path, flag)
        return result, out.getvalue() + err.getvalue()


class TestPriority(StudyDir):
    def test_flag_wins_over_study_and_ui(self):
        study = make_study("direct")
        self.write(study, {"selection": "direct"})
        (mode, source), _ = self.resolve(study, "surrogate")
        self.assertEqual((mode, source), ("surrogate", "cli flag"))

    def test_study_wins_over_ui(self):
        study = make_study("surrogate")
        self.write(study, {"selection": "direct"})
        (mode, source), _ = self.resolve(study)
        self.assertEqual((mode, source), ("surrogate", "study"))

    def test_ui_settings_win_over_default(self):
        study = make_study()
        self.write(study, {"selection": "direct", "samples": 8})
        (mode, source), _ = self.resolve(study)
        self.assertEqual((mode, source), ("direct", "study-ui-settings.json"))

    def test_default(self):
        study = make_study()
        self.write(study)
        (mode, source), _ = self.resolve(study)
        self.assertEqual((mode, source), ("surrogate", "default"))

    def test_invalid_ui_value_falls_through_with_warning(self):
        study = make_study()
        self.write(study, {"selection": "bogus"})
        (mode, source), text = self.resolve(study)
        self.assertEqual((mode, source), ("surrogate", "default"))
        self.assertIn("WARNING", text)
        self.assertIn("bogus", text)

    def test_invalid_study_value_falls_through_to_ui(self):
        study = make_study("nope")
        self.write(study, {"selection": "direct"})
        (mode, source), text = self.resolve(study)
        self.assertEqual((mode, source), ("direct", "study-ui-settings.json"))
        self.assertIn("WARNING", text)

    def test_unreadable_ui_settings_fall_through(self):
        study = make_study()
        self.write(study)
        (self.tmp / "study-ui-settings.json").write_text("{not json", encoding="utf-8")
        (mode, source), _ = self.resolve(study)
        self.assertEqual((mode, source), ("surrogate", "default"))

    def test_legacy_helper_keeps_study_only_semantics(self):
        self.assertEqual(run_study._resolve_selection({}), "surrogate")
        self.assertEqual(
            run_study._resolve_selection({"optimization": {"selection": "direct"}}),
            "direct")


class TestArgparse(unittest.TestCase):
    def test_invalid_flag_is_rejected(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            run_study.main(["--study", "s.json", "--optimize", "--selection", "bogus"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("--selection", err.getvalue())

    def test_flag_reaches_optimize(self):
        with mock.patch.object(run_study, "optimize_study", return_value=0) as opt, \
                mock.patch.object(run_study.runner, "cli_path", return_value="freecadcmd"), \
                contextlib.redirect_stderr(io.StringIO()):
            code = run_study.main(["--study", "s.json", "--optimize",
                                   "--selection", "direct"])
        self.assertEqual(code, 0)
        self.assertEqual(opt.call_args.kwargs.get("selection"), "direct")


def fake_fea(study, study_path, values_list, workdir, workers, mesh_override=None):
    records = []
    for values in values_list:
        a = float(values["A"])
        records.append({
            "ok": True, "values": dict(values), "peak_rss": 1,
            "param_hash": run_study.study_db.canonical_hash(values),
            "result": {"results": {"mass_kg": 0.01 * a, "mass_source": "cad",
                                   "max_stress_mpa": 40.0 / a,
                                   "max_displacement_mm": 1.0}}})
    return records


class TestOptimizationJson(StudyDir):
    def run_optimize(self, flag=None, samples=6):
        workdir = self.tmp / "wd"
        out = io.StringIO()
        with mock.patch.object(run_study, "_run_fea", side_effect=fake_fea), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = run_study.optimize_study(self.study_path, workdir, 0, samples, 1,
                                            selection=flag)
        artifact = json.loads((workdir / "optimization.json").read_text(encoding="utf-8"))
        return code, artifact, out.getvalue()

    def test_ui_settings_source_recorded_and_study_untouched(self):
        self.write(make_study(), {"selection": "direct"})
        before = self.study_path.read_bytes()
        mtime = self.study_path.stat().st_mtime_ns
        code, artifact, text = self.run_optimize()
        self.assertEqual(code, 0, text)
        self.assertEqual(artifact["selection_mode"], "direct")
        self.assertEqual(artifact["selection_source"], "study-ui-settings.json")
        self.assertIn("optimize: selection=direct (source: study-ui-settings.json)", text)
        self.assertEqual(self.study_path.read_bytes(), before)
        self.assertEqual(self.study_path.stat().st_mtime_ns, mtime)

    def test_flag_applied_in_memory_only(self):
        self.write(make_study("surrogate"))
        before = self.study_path.read_bytes()
        mtime = self.study_path.stat().st_mtime_ns
        code, artifact, text = self.run_optimize("direct")
        self.assertEqual(code, 0, text)
        self.assertEqual(artifact["selection_mode"], "direct")
        self.assertEqual(artifact["selection_source"], "cli flag")
        self.assertEqual(self.study_path.read_bytes(), before)
        self.assertEqual(self.study_path.stat().st_mtime_ns, mtime)

    def test_gui_path_written_selection_reports_study(self):
        from OptiFEM.gui import run_tab
        self.write(make_study())
        run_tab.write_selection(self.study_path, "direct")
        code, artifact, text = self.run_optimize()
        self.assertEqual(code, 0, text)
        self.assertEqual(artifact["selection_source"], "study")

    def test_surrogate_artifact_records_source(self):
        self.write(make_study())
        code, artifact, text = self.run_optimize(samples=24)
        self.assertIn("optimize: selection=surrogate (source: default)", text)
        self.assertEqual(artifact.get("selection_mode"), "surrogate", text)
        self.assertEqual(artifact.get("selection_source"), "default", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
