"""T-219 (G-082): report resolves run files from the export dir it is given."""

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

from OptiFEM.core import export_paths, report  # noqa: E402


def make_study(base, tag="A", legacy=False):
    """study.json + run-test/optimization.json + run-test/export/* (fake)."""
    base.mkdir(parents=True)
    study = base / "study.json"
    study.write_text(json.dumps({"name": "study-%s" % tag, "parameters": []}))
    workdir = base / "run-test"
    export_dir = workdir / "export"
    export_dir.mkdir(parents=True)
    (workdir / "optimization.json").write_text(
        json.dumps({"status": "passed", "tag": tag, "chosen": {"values": {}}}))
    manifest = {"schema": "optifem/export/v1", "study": str(study),
                "workdir": str(workdir), "export_dir": str(export_dir), "vtu": []}
    if not legacy:
        manifest.update(export_paths.relative_fields(export_dir, workdir, study))
    (export_dir / "export_manifest.json").write_text(json.dumps(manifest))
    (export_dir / "vtu_manifest.json").write_text(json.dumps({"entries": []}))
    (export_dir / "optimum.json").write_text(json.dumps({}))
    (export_dir / "results.schema.json").write_text(json.dumps({"columns": []}))
    (export_dir / "results.csv").write_text("a,feasible\n1,True\n")
    return study, workdir, export_dir


class ResolverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t219-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def load(self, export_dir):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            data = report.load_report_data(export_dir)
        return data, out.getvalue()

    def test_relative_fields_written(self):
        _study, _workdir, export_dir = make_study(self.tmp / "A")
        manifest = json.loads((export_dir / "export_manifest.json").read_text())
        self.assertEqual(manifest["workdir_rel"], "..")
        self.assertEqual(manifest["study_rel"], "../../study.json")

    def test_in_place_unchanged(self):
        study, workdir, export_dir = make_study(self.tmp / "A")
        data, _ = self.load(export_dir)
        self.assertEqual(data["optimization"]["tag"], "A")
        self.assertEqual(data["sources"]["study"].resolve(), study.resolve())
        self.assertEqual(data["sources"]["workdir"].resolve(), workdir.resolve())
        self.assertFalse(data["sources"]["fallback"])
        self.assertEqual(data["sources"]["notes"], [])

    def test_new_manifest_moved_folder(self):
        make_study(self.tmp / "A")
        shutil.move(str(self.tmp / "A"), str(self.tmp / "B"))
        export_dir = self.tmp / "B" / "run-test" / "export"
        data, _ = self.load(export_dir)
        self.assertEqual(data["sources"]["study"].resolve(),
                         (self.tmp / "B" / "study.json").resolve())
        self.assertEqual(data["sources"]["methods"],
                         {"optimization": "relative", "study": "relative"})
        self.assertFalse(data["sources"]["fallback"])

    def test_legacy_manifest_moved_folder(self):
        make_study(self.tmp / "A", legacy=True)
        shutil.move(str(self.tmp / "A"), str(self.tmp / "B"))
        export_dir = self.tmp / "B" / "run-test" / "export"
        data, _ = self.load(export_dir)
        sources = data["sources"]
        self.assertTrue(sources["legacy"])
        self.assertEqual(sources["methods"],
                         {"optimization": "export_dir.parent",
                          "study": "workdir-relative"})
        self.assertEqual(sources["workdir"].resolve(),
                         (self.tmp / "B" / "run-test").resolve())
        self.assertEqual(sources["study"].resolve(),
                         (self.tmp / "B" / "study.json").resolve())

    def test_copy_with_different_original_uses_copy_and_notes(self):
        make_study(self.tmp / "A", legacy=True)
        shutil.copytree(str(self.tmp / "A"), str(self.tmp / "C"))
        (self.tmp / "C" / "run-test" / "optimization.json").write_text(
            json.dumps({"status": "passed", "tag": "C", "chosen": {"values": {}}}))
        (self.tmp / "C" / "study.json").write_text(json.dumps({"name": "study-C"}))
        export_dir = self.tmp / "C" / "run-test" / "export"
        data, _ = self.load(export_dir)
        self.assertEqual(data["optimization"]["tag"], "C")
        self.assertEqual(data["study"]["name"], "study-C")
        notes = data["sources"]["notes"]
        self.assertEqual(len(notes), 2)
        self.assertIn(str(self.tmp / "A" / "run-test" / "optimization.json"), notes[0])
        self.assertIn(str(self.tmp / "C" / "run-test" / "optimization.json"), notes[0])
        record = export_paths.describe_sources(data["sources"], export_dir / "report")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for note in record["notes"]:
                print("report: %s" % note)
        self.assertIn("different content", out.getvalue())
        self.assertEqual(record["optimization"]["path"], "../../optimization.json")
        self.assertEqual(record["study"]["path"], "../../../study.json")
        self.assertEqual(len(record["optimization"]["sha256"]), 64)

    def test_copy_with_identical_original_has_no_note(self):
        make_study(self.tmp / "A")
        shutil.copytree(str(self.tmp / "A"), str(self.tmp / "C"))
        data, _ = self.load(self.tmp / "C" / "run-test" / "export")
        self.assertEqual(data["sources"]["notes"], [])

    def test_absolute_fallback_when_relative_missing(self):
        study, workdir, export_dir = make_study(self.tmp / "A", legacy=True)
        detached = self.tmp / "elsewhere" / "export"
        shutil.copytree(str(export_dir), str(detached))
        data, _ = self.load(detached)
        self.assertTrue(data["sources"]["fallback"])
        self.assertEqual(data["sources"]["methods"]["optimization"], "absolute")
        line = export_paths.summary_line(
            export_paths.describe_sources(data["sources"], detached / "report"))
        self.assertIn("FALLBACK", line)

    def test_nothing_resolvable_is_clear_error(self):
        make_study(self.tmp / "A")
        export_dir = self.tmp / "A" / "run-test" / "export"
        (self.tmp / "A" / "run-test" / "optimization.json").unlink()
        with self.assertRaises(RuntimeError) as ctx:
            report.load_report_data(export_dir)
        message = str(ctx.exception)
        self.assertIn(str(export_dir), message)
        self.assertIn("tried:", message)
        self.assertIn(str(self.tmp / "A" / "run-test" / "optimization.json"), message)
        self.assertEqual(type(ctx.exception).__name__, "ExportPathError")

    def test_missing_study_is_clear_error(self):
        make_study(self.tmp / "A")
        (self.tmp / "A" / "study.json").unlink()
        with self.assertRaises(RuntimeError) as ctx:
            report.load_report_data(self.tmp / "A" / "run-test" / "export")
        self.assertIn("study.json", str(ctx.exception))
        self.assertIn("tried:", str(ctx.exception))

    def test_report_model_names_sources(self):
        _study, _workdir, export_dir = make_study(self.tmp / "A")
        data, _ = self.load(export_dir)
        data["sources_record"] = export_paths.describe_sources(
            data["sources"], export_dir / "report")
        model = report.build_report_model(
            dict(data, vtu_manifest={"order": [], "scalar_range": {
                "displacement_magnitude": [0, 1], "von_mises_stress": [0, 1]}}), [])
        section = [s for s in model["sections"] if s["heading"] == "Data sources"]
        self.assertEqual(len(section), 1)
        text = " ".join(section[0]["paragraphs"])
        self.assertIn("../../optimization.json", text)
        self.assertIn(data["sources_record"]["study"]["sha256"], text)


def run_study_module():
    spec = importlib.util.spec_from_file_location("run_study_t219", ROOT / "run_study.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ExportWritesRelativeFields(unittest.TestCase):
    def test_export_manifest_has_rel_fields(self):
        tmp = Path(tempfile.mkdtemp(prefix="t219-export-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        study = tmp / "study.json"
        study.write_text("{}")
        source = tmp / "model.FCStd"
        source.write_bytes(b"model")
        workdir = tmp / "run-test"
        workdir.mkdir()
        (workdir / "optimization.json").write_text(
            json.dumps({"status": "passed", "chosen": {"values": {"a": 1}}}))
        export_dir = workdir / "export"
        m = run_study_module()

        def fake_csv(_study, _workdir, out, _materials=None):
            path = out / "results.csv"
            path.write_text("a\n1\n")
            (out / "results.schema.json").write_text("{}")
            return path, [{}], {"columns": ["a"]}

        def fake_vtu(_study, _workdir, out, _chosen, _pareto):
            path = out / "optimum.pvd"
            path.write_text("<pvd/>")
            (out / "vtu_manifest.json").write_text("{}")
            return path, {"entries": [], "order": [], "scalar_range": {}}

        def fake_model(_study, _path, _workdir, out, _chosen):
            path = out / "model_optimum.FCStd"
            path.write_bytes(b"copy")
            (out / "optimum.json").write_text("{}")
            return path, {}

        with mock.patch.object(m, "_study_load", return_value={}), \
                mock.patch.object(m, "_base_document", return_value=source), \
                mock.patch.object(m, "_export_csv", side_effect=fake_csv), \
                mock.patch.object(m, "_export_vtu_collection", side_effect=fake_vtu), \
                mock.patch.object(m, "_export_model_optimum", side_effect=fake_model), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(m.export_study(study, workdir, export_dir), 0)
        manifest = json.loads((export_dir / "export_manifest.json").read_text())
        self.assertEqual(manifest["workdir_rel"], "..")
        self.assertEqual(manifest["study_rel"], "../../study.json")
        self.assertEqual(manifest["workdir"], str(workdir.resolve()))


if __name__ == "__main__":
    unittest.main()
