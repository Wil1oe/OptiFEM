"""T-205 (G-058): null list-valued study keys read as empty, Study Save keeps
them as they are on disk, and an early run_study exit releases the lock."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import constraints  # noqa: E402
from OptiFEM.core import deck  # noqa: E402
from OptiFEM.core import parameters  # noqa: E402
from OptiFEM.core import study as study_mod  # noqa: E402
from OptiFEM.core import study_save  # noqa: E402


def operator_like_study():
    data = study_mod.empty_study("ring", "model.FCStd")
    data["parameters"] = [
        {"id": "OD", "type": "continuous", "min": 20, "max": 80,
         "value": 40.0, "binding": {"kind": "property", "object": "Pad",
                                     "property": "Length"}},
    ]
    data["couplings"] = None
    return data


class NullKeysAreEmpty(unittest.TestCase):
    def test_build_space_with_null_couplings(self):
        space = parameters.build_space(operator_like_study())
        self.assertEqual(space.couplings, [])
        self.assertEqual([v["name"] for v in space.variables], ["OD"])
        self.assertEqual(parameters.sampled_names(space), ["OD"])

    def test_build_space_with_null_parameters(self):
        study = operator_like_study()
        study["parameters"] = None
        space = parameters.build_space(study)
        self.assertEqual(space.variables, [])
        self.assertEqual(space.couplings, [])

    def test_valid_couplings_are_unchanged(self):
        study = operator_like_study()
        study["couplings"] = [{"a": "OD", "b": "OD"}]
        space = parameters.build_space(study)
        self.assertEqual(space.couplings, [{"a": "OD", "b": "OD"}])

    def test_constraints_null(self):
        study = {"constraints": None}
        self.assertEqual(constraints.evaluate({"max_stress": 1.0}, study), {})
        self.assertEqual(constraints.margins({}, study), {})

    def test_deck_step_with_null_loads_and_boundaries(self):
        mesh = deck.Mesh(nodes={}, elements={})
        lines = []
        deck._write_step(lines, mesh, {"loads": None, "boundaries": None},
                         {}, [])
        self.assertEqual(lines[0], "*STEP")
        self.assertEqual(lines[-1], "*END STEP")
        self.assertNotIn("*CLOAD", lines)
        self.assertNotIn("*BOUNDARY", lines)


class State:
    name = "ring"
    base_document = "model.FCStd"
    seed = 1

    def resolved_working_dir(self):
        return "/tmp/run"


class SaveKeepsNull(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t205-save-"))
        self.path = self.tmp / "study.json"

    def rows(self):
        return [{"id": "OD", "type": "continuous", "min": 20, "max": 80,
                 "value": 50.0, "binding": {"kind": "property",
                                            "object": "Pad",
                                            "property": "Length"}}]

    def write(self, data):
        self.path.write_text(json.dumps(data, indent=2) + "\n",
                             encoding="utf-8")

    def test_null_preserved_key_is_kept_as_on_disk(self):
        self.write(operator_like_study())
        study_save.save_merged(self.path, State(), self.rows())
        text = self.path.read_text(encoding="utf-8")
        self.assertIn('"couplings": null', text)
        self.assertEqual(json.loads(text)["parameters"][0]["value"], 50.0)

    def test_missing_preserved_key_is_not_invented_as_null(self):
        data = operator_like_study()
        del data["couplings"]
        self.write(data)
        study_save.save_merged(self.path, State(), self.rows())
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("couplings", saved)
        self.assertNotIn(None, [saved[key] for key in study_save.PRESERVED
                                if key in saved])

    def test_new_file_writes_no_null_preserved_key(self):
        target = self.tmp / "fresh" / "study.json"
        study_save.save_merged(target, State(), self.rows())
        saved = json.loads(target.read_text(encoding="utf-8"))
        for key in study_save.PRESERVED:
            if key in saved:
                self.assertIsNotNone(saved[key], key)

    def test_empty_containers_stay_empty(self):
        data = operator_like_study()
        data["couplings"] = []
        self.write(data)
        study_save.save_merged(self.path, State(), self.rows())
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["couplings"], [])
        self.assertEqual(saved["bolts"], [])
        self.assertEqual(saved["contacts"], {"pairs": [], "overrides": []})


def run_study_module():
    spec = importlib.util.spec_from_file_location("run_study_t205",
                                                  ROOT / "run_study.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class EarlyExitReleasesLock(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t205-lock-"))
        self.workdir = self.tmp / "wd"
        self.study = self.tmp / "study.json"
        self.study.write_text(json.dumps(operator_like_study()),
                              encoding="utf-8")
        self.m = run_study_module()

    def run_main(self, side_effect):
        lock_path = self.workdir / "campaign" / "lock.json"
        seen = {}

        def boom(_study):
            seen["locked"] = lock_path.is_file()
            raise side_effect

        with mock.patch.object(self.m.runner, "cli_path",
                               return_value="freecadcmd"), \
                mock.patch.object(self.m, "_sampled_parameter_check",
                                  side_effect=boom):
            with self.assertRaises(BaseException) as ctx:
                self.m.main(["--study", str(self.study), "--samples", "2",
                             "--workers", "1", "--workdir",
                             str(self.workdir)])
        self.assertTrue(seen.get("locked"), "lock was not taken first")
        self.assertFalse(lock_path.exists(), "lock.json left behind")
        return ctx.exception

    def assert_failed_status(self, needle):
        payload = self.m._status_payload(self.workdir.resolve())
        self.assertEqual(payload["state"], "failed")
        self.assertNotEqual(payload["state"], "stalled")
        self.assertIn(needle, payload["error"])

    def test_exception_after_lock_releases_it(self):
        exc = self.run_main(TypeError("'NoneType' object is not iterable"))
        self.assertIsInstance(exc, TypeError)
        self.assert_failed_status("NoneType")

    def test_system_exit_after_lock_releases_it(self):
        exc = self.run_main(SystemExit("validation failed: bad study"))
        self.assertIsInstance(exc, SystemExit)
        self.assert_failed_status("validation failed")

    def test_validation_return_releases_and_records(self):
        with mock.patch.object(self.m.runner, "cli_path",
                               return_value="freecadcmd"), \
                mock.patch.object(self.m, "_sampled_parameter_check",
                                  return_value="no sampled parameters"):
            code = self.m.main(["--study", str(self.study), "--samples", "2",
                                "--workdir", str(self.workdir)])
        self.assertEqual(code, 2)
        self.assertFalse((self.workdir / "campaign" / "lock.json").exists())
        self.assert_failed_status("no sampled parameters")

    def test_new_launch_clears_the_previous_exit_record(self):
        self.run_main(RuntimeError("first"))
        with mock.patch.object(self.m.runner, "cli_path",
                               return_value="freecadcmd"), \
                mock.patch.object(self.m, "_sampled_parameter_check",
                                  side_effect=lambda _s: self.assertFalse(
                                      self.m._read_exit(self.workdir.resolve()))
                                  or "stop here"):
            self.m.main(["--study", str(self.study), "--samples", "2",
                         "--workdir", str(self.workdir)])
        self.assert_failed_status("stop here")


if __name__ == "__main__":
    unittest.main(verbosity=2)
