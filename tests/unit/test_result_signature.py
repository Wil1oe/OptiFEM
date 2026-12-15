"""T-233 (G-115): one result signature for sample reuse.

The operator's optimize (6 mm, order 2, 24 samples) was stopped at 19/24;
Resume finished in 3 s claiming 24/24 because 7 of the planned parameter
hashes had Nov 14 results at order 1 with a finer mesh, and the store
deduplicated on the parameter hash only. These tests pin the result
signature (mesh, contact model, model file, study inputs) and every
consumer: the store and its migration, run_batch Start/Resume and its
progress counts, the optimize DOE/verify reuse and the training set, the
export scope, legacy rows, --plan-only and the staleness checks. Hermetic:
no FreeCAD, no solver (the stub variant or a fake _run_one).
"""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.cli import run_study  # noqa: E402
from OptiFEM.core import apply_optimum, mesh_settings, result_signature  # noqa: E402
from OptiFEM.core import runner, study_db  # noqa: E402
from OptiFEM.gui import run_tab  # noqa: E402
from runner.childcmd import python_child  # noqa: E402
from tests.envguard import fake_meminfo  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "study_small"
STUB = ROOT / "tools" / "stub_variant.py"

OLD_SCHEMA = """
CREATE TABLE runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    param_hash TEXT NOT NULL UNIQUE,
    parameters TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempt INTEGER NOT NULL DEFAULT 0,
    failure_code TEXT,
    worker TEXT,
    started_at TEXT,
    finished_at TEXT,
    wall_time REAL,
    result_path TEXT
, peak_rss_bytes INTEGER);
CREATE INDEX idx_runs_resume ON runs(status, run_id);
CREATE TABLE artifacts (key TEXT PRIMARY KEY, payload TEXT NOT NULL,
                        created_at TEXT NOT NULL);
"""


def _current_modules():
    """Use the modules in sys.modules now: another test of the suite may
    have re-imported the OptiFEM package, and run_study/runner import their
    helpers at call time."""
    import importlib
    global run_study, apply_optimum, mesh_settings, result_signature
    global runner, study_db, run_tab
    run_study = importlib.import_module("OptiFEM.cli.run_study")
    apply_optimum = importlib.import_module("OptiFEM.core.apply_optimum")
    mesh_settings = importlib.import_module("OptiFEM.core.mesh_settings")
    result_signature = importlib.import_module("OptiFEM.core.result_signature")
    runner = importlib.import_module("OptiFEM.core.runner")
    study_db = importlib.import_module("OptiFEM.core.study_db")
    run_tab = importlib.import_module("OptiFEM.gui.run_tab")


def quiet(function, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()) as out, \
            contextlib.redirect_stderr(io.StringIO()) as err:
        value = function(*args, **kwargs)
    return value, out.getvalue() + err.getvalue()


class Case(unittest.TestCase):
    def setUp(self):
        _current_modules()
        self.tmp = Path(tempfile.mkdtemp(prefix="t233-sig-"))
        shutil.copytree(FIXTURE, self.tmp / "study")
        self.study_path = self.tmp / "study" / "study.json"
        self.model = self.tmp / "study" / "model.FCStd"
        past = time.time() - 10000
        os.utime(self.model, (past, past))
        self.workdir = self.tmp / "run"
        mesh_settings.clear_override()

    def tearDown(self):
        mesh_settings.clear_override()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def study(self, **changes):
        study = json.loads(self.study_path.read_text())
        study.update(changes)
        return study

    def write_study(self, study):
        self.study_path.write_text(json.dumps(study, indent=2))

    def sig(self, study=None, mesh=None):
        return result_signature.for_study(study or self.study(), self.model,
                                          mesh=mesh)

    def legacy_variant(self, store_dir, values, mesh, result_mesh, job_after=False,
                       study=None):
        """A pre-T-233 variant: job.json (no signature) then result.json."""
        variant = Path(store_dir) / "variants" / study_db.canonical_hash(values)[:16]
        (variant / "run").mkdir(parents=True, exist_ok=True)
        job = runner.study_to_job(study or self.study(), values, self.model, variant)
        job["mesh"] = dict(mesh)
        now = time.time()
        (variant / "job.json").write_text(json.dumps(job))
        (variant / "run" / "result.json").write_text(json.dumps(
            {"status": "ok", "mesh": result_mesh, "results": {}}))
        job_time, result_time = (now - 100, now - 50) if not job_after else \
            (now - 10, now - 50)
        os.utime(variant / "job.json", (job_time, job_time))
        os.utime(variant / "run" / "result.json", (result_time, result_time))
        return variant


# --------------------------------------------------------------- signature
class TestSignature(Case):
    def test_stable(self):
        first = self.sig()["signature"]
        reordered = json.loads(json.dumps(self.study(), sort_keys=True))
        self.assertEqual(first, self.sig(reordered)["signature"])
        self.assertEqual(first, self.sig()["signature"])
        self.assertEqual(len(first), 64)

    def test_sensitive_to_everything_that_changes_a_result(self):
        base = self.sig()["signature"]
        study = self.study()
        changes = {
            "mesh size": dict(study, mesh={"size": 6, "order": 1}),
            "mesh order": dict(study, mesh={"size": 8, "order": 2}),
            "strategy": dict(study, joint_model="tie"),
            "material property": dict(study, material=dict(study["material"],
                                                           E=200000)),
            "load magnitude": dict(study, loads=[dict(study["loads"][0],
                                                      magnitude=-200)]),
        }
        fixed = json.loads(json.dumps(study))
        for item in fixed["parameters"]:
            if item["id"] == "Height":
                item.update(min=21, max=21, value=21)
        changes["fixed parameter value"] = fixed
        for name, changed in changes.items():
            self.assertNotEqual(self.sig(changed)["signature"], base, name)
        mesh_settings.set_override({"size": 6, "order": 1})
        self.assertNotEqual(self.sig()["signature"], base, "--mesh-size override")
        mesh_settings.clear_override()
        with open(self.model, "ab") as handle:
            handle.write(b"\0")
        self.assertNotEqual(self.sig()["signature"], base, "CAD bytes")

    def test_component_names_what_changed(self):
        base = self.sig()
        loads = self.study(loads=[dict(self.study()["loads"][0], magnitude=-5)])
        changed = self.sig(loads)
        self.assertEqual([key for key in result_signature.COMPONENTS
                          if base["components"][key] != changed["components"][key]],
                         ["inputs"])
        self.assertEqual(result_signature.difference(changed, base),
                         "different study inputs")
        mesh = self.sig(mesh={"size": 6, "order": 2})
        self.assertEqual(result_signature.difference(mesh, base),
                         "different mesh: 6 mm, order 2")

    def test_insensitive_to_run_settings(self):
        base = self.sig()["signature"]
        study = self.study()
        same = {
            "timeout": dict(study, solver={"timeout_s": 9999}),
            "selection and limits": dict(study, optimization={
                "selection": "direct", "samples": 96, "seed": 7,
                "limits": {"max_stress_mpa": 1.0, "max_displacement_mm": 0.1}}),
            "ui settings": dict(study, ui={"workers": 7, "threads": 3}),
            "name": dict(study, name="renamed"),
        }
        for name, changed in same.items():
            self.assertEqual(self.sig(changed)["signature"], base, name)
        job = runner.study_to_job(study, {"Length": 17.0, "Width": 18.0,
                                          "Height": 20}, self.model, self.tmp,
                                  threads_per_worker=1)
        threaded = dict(job, threads_per_worker=4, timeout_s=1, id="other",
                        workdir="elsewhere", freecad_cli="/x/FreeCADCmd")
        self.assertEqual(result_signature.for_job(job, study, self.model)["signature"],
                         result_signature.for_job(threaded, study, self.model)["signature"])

    def test_varied_values_and_file_paths_are_not_in_it(self):
        study = self.study()
        one = runner.study_to_job(study, {"Length": 17.0, "Width": 18.0, "Height": 20},
                                  self.model, self.tmp)
        two = runner.study_to_job(study, {"Length": 23.0, "Width": 16.5, "Height": 20},
                                  self.model, self.tmp)
        self.assertEqual(result_signature.for_job(one, study, self.model)["signature"],
                         result_signature.for_job(two, study, self.model)["signature"])
        moved = dict(one, materials={"Steel": dict(one["materials"]["Steel"],
                                                   source="/elsewhere/m.csv", row=9)})
        self.assertEqual(result_signature.inputs_payload(moved, ["Length", "Width"]),
                         result_signature.inputs_payload(one, ["Length", "Width"]))

    def test_documents_what_is_excluded(self):
        doc = result_signature.__doc__
        for word in ("workers", "threads", "timeout", "selection", "limits",
                     "samples", "seed", "UI setting"):
            self.assertIn(word, doc)


# ------------------------------------------------------------ store schema
class TestStoreMigration(Case):
    def old_store(self, path, rows):
        connection = sqlite3.connect(str(path))
        connection.executescript(OLD_SCHEMA)
        for run_id, values, status, peak in rows:
            connection.execute(
                "INSERT INTO runs (run_id, param_hash, parameters, status,"
                " wall_time, peak_rss_bytes) VALUES (?,?,?,?,?,?)",
                (run_id, study_db.canonical_hash(values), json.dumps(values),
                 status, 1.5, peak))
        connection.commit()
        connection.close()

    def test_migration_keeps_every_row_and_allows_signed_duplicates(self):
        path = self.tmp / "study.db"
        rows = [(121, {"a": 1.0}, "done", 123), (122, {"a": 2.0}, "done", None),
                (139, {"a": 3.0}, "failed", 456)]
        self.old_store(path, rows)
        store = study_db.RunStore(path)
        columns = [row[1] for row in store.connection.execute("PRAGMA table_info(runs)")]
        for name in ("signature", "variant", "peak_rss_bytes"):
            self.assertIn(name, columns)
        got = store.rows()
        self.assertEqual([(r["run_id"], r["status"], r["peak_rss_bytes"],
                           r["signature"]) for r in got],
                         [(121, "done", 123, None), (122, "done", None, None),
                          (139, "failed", 456, None)])
        # Unsigned duplicates are still refused (old rule) ...
        self.assertFalse(store.enqueue({"a": 1.0}))
        # ... a signed row of the same vector is a new row in a new folder.
        self.assertTrue(store.enqueue({"a": 1.0}, signature="b" * 64))
        new = store.get(study_db.canonical_hash({"a": 1.0}), "b" * 64)
        self.assertGreater(new["run_id"], 139)
        self.assertEqual(new["variant"],
                         study_db.canonical_hash({"a": 1.0})[:16] + "-bbbbbbbb")
        self.assertEqual(store.get_row(121)["status"], "done")
        self.assertFalse(store.enqueue({"a": 1.0}, signature="b" * 64))
        store.close()
        again = study_db.RunStore(path)          # idempotent
        self.assertEqual(len(again.rows()), 4)
        again.close()

    def test_read_only_readers_see_legacy_and_migrated_stores(self):
        path = self.tmp / "legacy.db"
        self.old_store(path, [(1, {"a": 1.0}, "done", None)])
        rows = study_db.read_rows(path)
        self.assertIsNone(rows[0].get("signature"))
        self.assertEqual(study_db.variant_name(rows[0]),
                         study_db.canonical_hash({"a": 1.0})[:16])
        counts = study_db.status_counts(path)
        self.assertEqual(counts["done"], 1)

    def test_claim_and_counts_by_signature(self):
        store = study_db.RunStore(self.tmp / "s.db")
        store.enqueue({"a": 1.0}, signature="A")
        store.enqueue({"a": 1.0}, signature="B")
        self.assertEqual(store.counts("A")["pending"], 1)
        self.assertEqual(store.counts()["pending"], 2)
        row = store.claim("w", "B")
        self.assertEqual(row["signature"], "B")
        self.assertIsNone(store.claim("w", "B"))
        store.close()


# ------------------------------------------------------------ legacy rows
class TestLegacyRows(Case):
    VALUES = {"Length": 17.0, "Width": 18.0, "Height": 20}

    def test_provable_legacy_row_gets_the_same_signature(self):
        current = self.sig()
        variant = self.legacy_variant(self.workdir, self.VALUES, {"size": 8, "order": 1},
                                      {"mesh_size": 8.0, "mesh_order_requested": 1,
                                       "mesh_order": 1})
        info, reason = result_signature.derive_legacy(variant, current, self.study(),
                                                      self.model)
        self.assertIsNone(reason)
        self.assertEqual(info["signature"], current["signature"])

    def test_without_mesh_size_it_is_not_derivable(self):
        variant = self.legacy_variant(self.workdir, self.VALUES, {"size": 8, "order": 1},
                                      {"mesh_order": 1, "elements": 89638})
        info, reason = result_signature.derive_legacy(variant, self.sig(),
                                                      self.study(), self.model)
        self.assertIsNone(info)
        self.assertEqual(reason, "different mesh: order 1, 89638 elements")

    def test_job_rewritten_after_the_result_is_not_proof(self):
        variant = self.legacy_variant(self.workdir, self.VALUES, {"size": 8, "order": 1},
                                      {"mesh_size": 8.0, "mesh_order_requested": 1},
                                      job_after=True)
        info, _reason = result_signature.derive_legacy(variant, self.sig(),
                                                       self.study(), self.model)
        self.assertIsNone(info)

    def test_model_changed_after_the_run_is_not_proof(self):
        variant = self.legacy_variant(self.workdir, self.VALUES, {"size": 8, "order": 1},
                                      {"mesh_size": 8.0, "mesh_order_requested": 1})
        os.utime(self.model, None)
        info, reason = result_signature.derive_legacy(variant, self.sig(),
                                                      self.study(), self.model)
        self.assertIsNone(info)
        self.assertIn("model file", reason)

    def test_changed_inputs_are_named(self):
        old = self.study()
        variant = self.legacy_variant(self.workdir, self.VALUES, {"size": 8, "order": 1},
                                      {"mesh_size": 8.0, "mesh_order_requested": 1},
                                      study=old)
        now = self.study(loads=[dict(old["loads"][0], magnitude=-300)])
        current = self.sig(now)
        info, reason = result_signature.derive_legacy(variant, current, now, self.model)
        self.assertIsNotNone(info)
        self.assertNotEqual(info["signature"], current["signature"])
        self.assertEqual(result_signature.difference(info, current),
                         "different study inputs")

    def test_unprovable_legacy_rows_are_rerun_never_done(self):
        store = study_db.RunStore(self.workdir / "study.db")
        store.enqueue(self.VALUES)
        row = store.get(study_db.canonical_hash(self.VALUES))
        store.finish(row["run_id"], "done", wall_time=1.0)
        self.legacy_variant(self.workdir, self.VALUES, {"size": 8, "order": 1},
                            {"mesh_order": 1})
        current = self.sig()
        got, plan = result_signature.resolve(store, self.VALUES, current, self.workdir,
                                             self.study(), self.model)
        self.assertTrue(plan["new"])
        self.assertEqual(got["status"], "pending")
        self.assertEqual(len(plan["ignored"]), 1)
        self.assertEqual(store.get_row(row["run_id"])["status"], "done")
        self.assertIsNone(store.get_row(row["run_id"])["signature"])
        store.close()


# --------------------------------------------------------------- run_batch
class TestRunBatch(Case):
    def batch(self, samples, resume=False):
        return quiet(runner.run_batch, self.study_path, samples=samples, workers=2,
                     workdir=self.workdir, command=python_child(STUB), stub=True,
                     resume=resume, progress_token="T")

    def test_operator_case_17_matching_7_other_mesh(self):
        study = self.study()
        _space, variants = runner.prepare_variants(study, 24, 0)
        store_dir = self.workdir
        store = study_db.RunStore(store_dir / "study.db")
        for index, values in enumerate(variants):
            store.enqueue(values)
            row = store.get(study_db.canonical_hash(values))
            store.finish(row["run_id"], "done", wall_time=1.0,
                         result_path="x")
            if index < 17:
                self.legacy_variant(store_dir, values, {"size": 8, "order": 1},
                                    {"mesh_size": 8.0, "mesh_order_requested": 1,
                                     "mesh_order": 1, "elements": 120})
            else:
                self.legacy_variant(store_dir, values, {"size": 8, "order": 1},
                                    {"mesh_order": 1, "elements": 34000 + index},
                                    job_after=True)
        store.close()
        old_results = {path: path.read_text() for path in
                       store_dir.glob("variants/*/run/result.json")}
        summary, log = self.batch(24, resume=True)
        self.assertIn("reusing 17 finished samples with the same mesh/inputs", log)
        self.assertIn("7 earlier results ignored (different mesh: order 1, "
                      "34017–34023 elements)", log)
        self.assertIn("; 7 to run", log)
        self.assertEqual((summary["reuse"]["reused"], summary["reuse"]["ignored"],
                          summary["reuse"]["to_run"]), (17, 7, 7))
        self.assertEqual(summary["enqueued"], 7)
        self.assertEqual(len(summary["variants"]), 7, "7 run, 17 reused")
        progress = runner.read_progress(self.workdir)
        self.assertEqual((progress["total"], progress["done"], progress["reused"],
                          progress["ignored"]), (24, 24, 17, 7))
        self.assertIn("7 to run", progress["reuse_text"])
        store = study_db.RunStore(store_dir / "study.db")
        rows = store.rows()
        store.close()
        self.assertEqual(len(rows), 31, "old rows are kept, 7 new rows")
        self.assertEqual(sum(1 for r in rows if r["signature"] is None), 7)
        for path, text in old_results.items():
            self.assertEqual(path.read_text(), text, "older results never overwritten")

    def test_mesh_change_reruns_everything_and_keeps_old_rows(self):
        first, _ = self.batch(6)
        self.assertEqual(first["completed"], 6)
        mesh_settings.set_override({"size": 10, "order": 1})
        second, log = self.batch(6)
        self.assertEqual(second["reuse"]["reused"], 0)
        self.assertEqual(second["reuse"]["ignored"], 6)
        self.assertIn("different mesh: 8 mm, order 1", log)
        self.assertEqual(len(second["variants"]), 6)
        self.assertEqual(second["counts"]["done"], 6)
        store = study_db.RunStore(self.workdir / "study.db")
        rows = store.rows()
        store.close()
        self.assertEqual(len(rows), 12)
        self.assertEqual(len({r["signature"] for r in rows}), 2)
        third, log = self.batch(6, resume=True)
        self.assertEqual((third["reuse"]["reused"], len(third["variants"])), (6, 0))
        progress = runner.read_progress(self.workdir)
        self.assertEqual((progress["done"], progress["reused"]), (6, 6))

    def test_pending_rows_of_another_signature_are_not_claimed(self):
        mesh_settings.set_override({"size": 10, "order": 1})
        other = self.sig()["signature"]
        mesh_settings.clear_override()
        store = study_db.RunStore(self.workdir / "study.db")
        store.enqueue({"Length": 99.0}, signature=other)
        store.close()
        summary, _log = self.batch(2)
        self.assertEqual(len(summary["variants"]), 2)
        store = study_db.RunStore(self.workdir / "study.db")
        pending = [r for r in store.rows() if r["status"] == "pending"]
        store.close()
        self.assertEqual([r["signature"] for r in pending], [other])

    def test_job_and_result_carry_the_signature(self):
        summary, _ = self.batch(1)
        store = study_db.RunStore(self.workdir / "study.db")
        row = store.rows()[0]
        store.close()
        job = json.loads((study_db.variant_dir(self.workdir, row) / "job.json").read_text())
        self.assertEqual(job["result_signature"]["signature"], row["signature"])
        self.assertEqual(summary["result_signature"]["signature"], row["signature"])


# ------------------------------------------------------------- optimize
class TestOptimizePhases(Case):
    VALUES = [{"Length": 16.0 + i * 0.25, "Width": 17.0, "Height": 20}
              for i in range(8)]

    def run_fea(self, values, store_dir, mesh_override=None, resume=True):
        launched = []

        def fake_run_one(command, job_path, variant_dir, timeout, guard=None,
                         registry=None, stub=False):
            launched.append(Path(variant_dir).name)
            out = Path(variant_dir) / "run" / "result.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"status": "ok", "mesh": {"mesh_size": 1}}))
            return {"returncode": 0, "timed_out": False, "wall_time": 0.1,
                    "peak_rss": 0, "log": "", "oom": False}
        import importlib
        core_runner = importlib.import_module("OptiFEM.core.runner")
        saved = dict(run_study._MEMORY)
        run_study._MEMORY.update({"resume": resume, "timeout_s": 60,
                                  "started": time.time(), "root": str(self.workdir),
                                  "stores": {}, "signatures": {}})
        try:
            with fake_meminfo(), \
                    mock.patch.object(core_runner, "_run_one", side_effect=fake_run_one), \
                    mock.patch.object(core_runner, "cli_command", return_value=["x"]), \
                    mock.patch.object(core_runner, "cli_path", return_value="x"):
                records, log = quiet(run_study._run_fea, self.study(), self.study_path,
                                     values, store_dir, 2, mesh_override=mesh_override)
            memory = dict(run_study._MEMORY)
        finally:
            run_study._MEMORY.clear()
            run_study._MEMORY.update(saved)
        return records, launched, log, memory

    def seed(self, store_dir, signed_current, signed_other, other_info):
        """Finished signed rows as a real run leaves them (result.json with
        the job's result_signature)."""
        store = study_db.RunStore(Path(store_dir) / "study.db")
        current_info = self.sig()
        for index, values in enumerate(self.VALUES):
            if index >= signed_current + signed_other:
                continue
            info = current_info if index < signed_current else other_info
            signature = info["signature"]
            store.enqueue(values, signature=signature)
            row = store.get(study_db.canonical_hash(values), signature)
            variant = study_db.variant_dir(store_dir, row)
            (variant / "run").mkdir(parents=True, exist_ok=True)
            (variant / "run" / "result.json").write_text(json.dumps(
                {"status": "ok", "marker": signature[:4],
                 "result_signature": result_signature.stamp({}, info)[
                     "result_signature"]}))
            store.finish(row["run_id"], "done", None, None, 1.0)
        store.close()

    def test_resume_runs_only_the_missing_and_training_set_is_one_signature(self):
        doe = self.workdir / "doe"
        other_info = self.sig(mesh={"size": 10, "order": 2})
        other = other_info["signature"]
        self.seed(doe, 5, 3, other_info)
        records, launched, log, memory = self.run_fea(self.VALUES, doe)
        self.assertEqual(len(launched), 3)
        self.assertIn("reusing 5 finished samples", log)
        self.assertIn("3 earlier results ignored", log)
        self.assertIn("3 to run", log)
        current = self.sig()["signature"]
        self.assertEqual({record["signature"] for record in records}, {current})
        self.assertEqual(sum(1 for r in records if r.get("kept")), 5)
        for record in records:
            payload = json.loads(Path(record["result_path"]).read_text())
            self.assertNotEqual(payload.get("marker"), other[:4],
                                "a training/candidate row of another mesh")
        run_study._MEMORY["signatures"] = memory["signatures"]
        try:
            kept, log = quiet(run_study._signed_records, records, "doe",
                              "surrogate training set")
        finally:
            run_study._MEMORY.pop("signatures", None)
        self.assertEqual(len(kept), 8)
        self.assertIn("result signature %s" % current[:12], log)
        progress = runner.read_progress(doe)
        self.assertEqual((progress["total"], progress["done"], progress["reused"],
                          progress["ignored"]), (8, 8, 5, 3))
        store = memory["stores"]["doe"]
        self.assertEqual(store["signature"], current)

    def test_signed_records_drop_other_signatures(self):
        records = [{"ok": True, "signature": "A"}, {"ok": True, "signature": "B"},
                   {"ok": False}]
        run_study._MEMORY["signatures"] = {"doe": {"signature": "A",
                                                   "mesh_text": "8 mm, order 1"}}
        try:
            kept, log = quiet(run_study._signed_records, records, "doe",
                              "direct candidates")
        finally:
            run_study._MEMORY.pop("signatures", None)
        self.assertEqual(kept, [records[0], records[2]])
        self.assertIn("1 row(s) of another signature dropped", log)

    def test_start_reruns_but_keeps_other_signature_rows(self):
        doe = self.workdir / "doe"
        other_info = self.sig(mesh={"size": 10, "order": 1})
        other = other_info["signature"]
        self.seed(doe, 0, 8, other_info)
        _records, launched, log, _memory = self.run_fea(self.VALUES, doe, resume=False)
        self.assertEqual(len(launched), 8)
        self.assertIn("8 earlier results ignored (different mesh: 10 mm, order 1)", log)
        store = study_db.RunStore(doe / "study.db")
        rows = store.rows()
        store.close()
        self.assertEqual(len(rows), 16)
        for row in rows:
            if row["signature"] == other:
                payload = json.loads((study_db.variant_dir(doe, row) / "run" /
                                      "result.json").read_text())
                self.assertEqual(payload["marker"], other[:4])

    def test_verify_has_its_own_signature(self):
        verify = self.workdir / "verify"
        self.seed(verify, 1, 0, None)          # a row at the DOE mesh
        fine = {"size": 5.333, "order": 1}
        _records, launched, _log, memory = self.run_fea(self.VALUES[:1], verify,
                                                        mesh_override=fine)
        self.assertEqual(len(launched), 1, "a DOE-mesh row is not a verify result")
        self.assertNotEqual(memory["signatures"]["verify"]["signature"],
                            self.sig()["signature"])
        _records, launched, _log, _memory = self.run_fea(self.VALUES[:1], verify,
                                                         mesh_override=fine)
        self.assertEqual(launched, [], "the verify row itself is reused")


# --------------------------------------------------------------- export
class TestExportScope(Case):
    def test_scope_reads_only_rows_of_the_recorded_signature(self):
        doe = self.workdir / "doe"
        store = study_db.RunStore(doe / "study.db")
        hashes = []
        for index in range(3):
            values = {"Length": 16.0 + index}
            hashes.append(study_db.canonical_hash(values))
            for signature in ("A" * 64, "B" * 64):
                store.enqueue(values, signature=signature)
                row = store.get(hashes[-1], signature)
                store.finish(row["run_id"], "done", None, None, 1.0)
        store.close()
        optimization = {"stores": [{"path": "doe", "phase": "doe", "token": "t",
                                    "mesh": {"size": 8, "order": 1},
                                    "signature": "A" * 64, "hashes": hashes}]}
        scope = run_study.export_scope(self.workdir, optimization)
        self.assertEqual(len(scope["rows"]), 3)
        self.assertEqual({entry["row"]["signature"] for entry in scope["rows"]},
                         {"A" * 64})
        self.assertEqual(scope["stores"][0]["other_mesh"], 3)
        self.assertEqual({entry["variant"].name[-8:] for entry in scope["rows"]
                          if "-" in entry["variant"].name}, set())


    def test_report_scope_line_names_the_signature_filter(self):
        from OptiFEM.core import report
        line = report.scope_line({"scope": {"source": "recorded", "stores": [
            {"store": "doe", "exported": 24, "other_mesh": 7,
             "signature": "abcdef123456"}]}})
        self.assertIn("doe 24", line)
        self.assertIn("same result signature only, 7 row(s) of another mesh or "
                      "inputs skipped", line)


# --------------------------------------------------------------- plan only
class TestPlanOnly(Case):
    def test_plan_reads_without_writing(self):
        study = self.study()
        from OptiFEM.core import doe as doe_mod, parameters
        space = parameters.build_space(study)
        active = run_study._active_variables(space)
        values = [run_study._values_from_norm(space, row)
                  for row in doe_mod.latin_hypercube(6, len(active), 0)]
        doe = self.workdir / "doe"
        store = study_db.RunStore(doe / "study.db")
        for index, item in enumerate(values):
            store.enqueue(item)
            row = store.get(study_db.canonical_hash(item))
            store.finish(row["run_id"], "done", None, None, 1.0)
            mesh = ({"mesh_size": 8.0, "mesh_order_requested": 1} if index < 4
                    else {"mesh_order": 1, "elements": 9})
            self.legacy_variant(doe, item, {"size": 8, "order": 1}, mesh)
        store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        store.close()
        for suffix in ("-wal", "-shm"):
            Path(str(doe / "study.db") + suffix).unlink(missing_ok=True)
        before = (doe / "study.db").read_bytes()
        payload, log = quiet(run_study.optimize_reuse_plan, self.study_path,
                             self.workdir, samples=6, seed=0, resume=True)
        self.assertEqual((payload["reused"], payload["to_run"], payload["ignored"]),
                         (4, 2, 2))
        self.assertEqual(payload["legacy_derived"], 4)
        self.assertIn("plan only, nothing solved", log)
        self.assertEqual((doe / "study.db").read_bytes(), before)
        self.assertFalse(Path(str(doe / "study.db") + "-wal").exists())


# --------------------------------------------------------------- staleness
class TestStaleness(Case):
    def optimization(self, study):
        info = self.sig(study)
        data = {"status": "passed", "chosen": {"values": {}},
                "mesh": mesh_settings.effective_mesh(study),
                "result_signature": run_study._signature_record(info)}
        self.workdir.mkdir(parents=True, exist_ok=True)
        (self.workdir / "optimization.json").write_text(json.dumps(data))
        return data

    def test_unchanged_study_is_not_stale(self):
        study = self.study()
        self.optimization(study)
        stale = result_signature.staleness(study, self.workdir,
                                           study_path=self.study_path)
        self.assertFalse(stale["stale"])

    def test_input_change_is_stale_with_a_reason(self):
        study = self.study()
        self.optimization(study)
        changed = dict(study, loads=[dict(study["loads"][0], magnitude=-1)])
        stale = run_tab.mesh_stale(changed, self.workdir, self.study_path)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["reason"], "inputs")
        self.assertIn("different study inputs (study inputs changed)", stale["message"])
        model = dict(study, joint_model="tie")
        self.assertIn("contact model", run_tab.mesh_stale(
            model, self.workdir, self.study_path)["message"])

    def test_mesh_change_keeps_the_t222_wording(self):
        study = self.study()
        self.optimization(study)
        changed = dict(study, mesh={"size": 6, "order": 1})
        stale = run_tab.mesh_stale(changed, self.workdir, self.study_path)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["reason"], "mesh")
        self.assertTrue(stale["message"].startswith(
            "Results were computed with mesh 8 mm, order 1; study now uses mesh "
            "6 mm, order 1"))

    def test_apply_optimum_guard_names_input_changes(self):
        study = self.study()
        optimization = self.optimization(study)
        changed = dict(study, material=dict(study["material"], E=1.0))
        self.write_study(changed)
        details = apply_optimum.guard_details(self.study_path, changed, optimization,
                                              self.workdir)
        codes = {item["code"]: item for item in details}
        self.assertIn("inputs", codes)
        self.assertTrue(codes["inputs"]["overridable"])
        self.assertNotIn("mesh", codes)

    def test_results_without_a_signature_compare_the_mesh_only(self):
        study = self.study()
        self.workdir.mkdir(parents=True, exist_ok=True)
        (self.workdir / "optimization.json").write_text(json.dumps(
            {"mesh": {"size": 8, "order": 1}}))
        changed = dict(study, loads=[dict(study["loads"][0], magnitude=-1)])
        self.assertFalse(run_tab.mesh_stale(changed, self.workdir,
                                            self.study_path)["stale"])


class TestMessages(unittest.TestCase):
    def setUp(self):
        _current_modules()

    def test_reuse_line(self):
        reasons = ["different mesh: order 1, 89638 elements"] * 1 + \
            ["different mesh: order 1, 33855 elements"] * 6
        self.assertEqual(
            result_signature.reuse_text(17, reasons, 7),
            "reusing 17 finished samples with the same mesh/inputs; 7 earlier "
            "results ignored (different mesh: order 1, 33855–89638 elements); "
            "7 to run")

    def test_progress_label_shows_ignored(self):
        payload = {"progress": {"total": 24, "done": 17, "reused": 17,
                                "ignored": 7, "phase": "doe", "workers": 2,
                                "reuse_text": "reusing 17 ..."}}
        display = run_tab.progress_display("optimize", payload)
        self.assertIn("7 ignored (other mesh/inputs)", display["label"])
        self.assertEqual(display["reuse"], "reusing 17 ...")


if __name__ == "__main__":
    unittest.main()
